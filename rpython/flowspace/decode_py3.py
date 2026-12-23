"""
Decoder for the bytecode of Python 3 hosts, CPython 3.12 and later.

The dis module reads the code object: it resolves what differs between
bytecode versions, EXTENDED_ARG, the inline cache entries and the unit and
direction of jumps.  What it leaves to us, the encodings of arguments that
change from one version to the next, is normalized here before the
instructions are built, and a few passes fuse instruction sequences that
mean one RPython operation.
"""
import dis
import opcode
from bisect import bisect_left

from rpython.flowspace import instr as I
from rpython.flowspace.bytecode import (
    BytecodeCorruption, ExceptionTable, LineTable)
from rpython.flowspace.decoder import Decoder
from rpython.flowspace.operation import op
from rpython.tool.twothree import builtins

JUMP_OPCODES = frozenset(getattr(opcode, 'hasjump',
                                 opcode.hasjrel + opcode.hasjabs))


# ____________________________________________________________
# Normalizing the arguments

_ARGUMENT_DECODERS = {}

def _decodes(*opnames):
    def register(func):
        for opname in opnames:
            _ARGUMENT_DECODERS[opname] = func
        return func
    return register

def _normalize(instr, code):
    """(opname, oparg) of a dis instruction, as the decoding table takes
    them.

    The table gets one encoding for all hosts; the host-specific
    encodings of the arguments are unpacked here.
    """
    decoder = _ARGUMENT_DECODERS.get(instr.opname)
    if decoder is not None:
        return decoder(instr, code)
    if instr.opcode in JUMP_OPCODES:
        return instr.opname, instr.argval
    if instr.arg is None:
        return instr.opname, 0
    return instr.opname, instr.arg

@_decodes('LOAD_FAST_LOAD_FAST', 'LOAD_FAST_BORROW_LOAD_FAST_BORROW',
          'STORE_FAST_LOAD_FAST', 'STORE_FAST_STORE_FAST')
def _decode_two_locals(instr, code):
    return instr.opname, (instr.arg >> 4, instr.arg & 15)

@_decodes('COMPARE_OP')
def _decode_comparison(instr, code):
    # 3.12 shifts the operator by 4 bits, 3.13+ by 5 and adds a flag that
    # coerces the result to bool; dis names the operator either way
    operator = instr.argval
    if operator.startswith('bool('):
        operator = operator[len('bool('):-1]
    return instr.opname, opcode.cmp_op.index(operator)

@_decodes('BINARY_OP')
def _decode_binary_operator(instr, code):
    return instr.opname, instr.argrepr

def _iterator_slots():
    """How many values GET_ITER pushes: 3.15 adds one next to the
    iterator"""
    get_iter = opcode.opmap['GET_ITER']
    if get_iter >= opcode.HAVE_ARGUMENT:
        return 1 + dis.stack_effect(get_iter, 0)
    return 1 + dis.stack_effect(get_iter)

ITERATOR_SLOTS = _iterator_slots()

@_decodes('GET_ITER')
def _decode_get_iter(instr, code):
    if ITERATOR_SLOTS == 2:
        return 'GET_ITER_PUSH_NULL', 0
    return instr.opname, 0

@_decodes('FOR_ITER')
def _decode_for_iter(instr, code):
    if dis.stack_effect(instr.opcode, instr.arg, jump=True) > 0:
        # 3.12+: an exhausted iterator stays on the stack, and the jump
        # lands on END_FOR, which pops it with a placeholder above it
        return 'FOR_ITER_TO_END_FOR', (instr.argval, ITERATOR_SLOTS - 1)
    return instr.opname, instr.argval

@_decodes('END_FOR', 'POP_ITER')
def _decode_pops(instr, code):
    # END_FOR pops two values on 3.12, one on 3.13+; POP_ITER pops the
    # iterator's slots
    return instr.opname, -dis.stack_effect(instr.opcode)

@_decodes('IMPORT_NAME')
def _decode_import_name(instr, code):
    # 3.15 adds the flags of lazy imports
    return instr.opname, code.co_names.index(instr.argval)

@_decodes('LOAD_DEREF', 'STORE_DEREF', 'DELETE_DEREF', 'LOAD_CLOSURE')
def _decode_free_variable(instr, code):
    # Python 3.11+ numbers these across locals, cells and free variables.
    # RPython functions have no cell variables, so an index into
    # co_freevars means the same on every host.
    return instr.opname, code.co_freevars.index(instr.argval)

@_decodes('CALL_INTRINSIC_1')
def _decode_intrinsic(instr, code):
    if instr.argrepr == 'INTRINSIC_STOPITERATION_ERROR':
        # PEP 479 turns a StopIteration leaving a generator into a
        # RuntimeError; RPython generators keep Python 2's semantics.  As
        # a NOP, the handler around the generator body only re-raises.
        return 'NOP', 0
    return instr.opname, instr.argrepr

def _null_goes_first():
    """Whether the host puts the NULL of a call below the callable (3.11
    and 3.12) or above it (3.13+)."""
    for instr in dis.get_instructions((lambda f: f()).__code__):
        if instr.opname == 'PUSH_NULL':
            return True
        if instr.opname.startswith('LOAD_FAST'):
            return False

NULL_GOES_FIRST = _null_goes_first()

@_decodes('LOAD_COMMON_CONSTANT')
def _decode_common_constant(instr, code):
    # the argument indexes a table of constants, which dis keeps privately
    # and names in argrepr
    table = getattr(dis, '_common_constants', None)
    if table is not None:
        return instr.opname, table[instr.arg]
    if instr.argrepr == 'None':
        return instr.opname, None
    return instr.opname, getattr(builtins, instr.argrepr)

@_decodes('LOAD_SPECIAL')
def _decode_load_special(instr, code):
    # the argument indexes a table of special method names, which dis
    # shows as argrepr
    return instr.opname, instr.argrepr

@_decodes('WITH_EXCEPT_START')
def _decode_with_except_start(instr, code):
    # below the exception, the previous exception and lasti: __exit__, and
    # on 3.14, which loads it with LOAD_SPECIAL, its self or NULL
    if 'LOAD_SPECIAL' in opcode.opmap:
        return instr.opname, 4
    return instr.opname, 3

@_decodes('MAKE_FUNCTION')
def _decode_make_function(instr, code):
    if instr.arg is None:
        # 3.13+: SET_FUNCTION_ATTRIBUTE sets the rest afterwards
        return instr.opname, 0
    # 3.12: the flags of SET_FUNCTION_ATTRIBUTE, all at once; not
    # Python 2's number of defaults
    return 'MAKE_FUNCTION_FLAGS', instr.arg

@_decodes('LOAD_GLOBAL')
def _decode_load_global(instr, code):
    nameindex = code.co_names.index(instr.argval)
    if dis.stack_effect(instr.opcode, instr.arg) == 2:
        # 3.11+ flag bit: push a NULL for CALL as well
        if NULL_GOES_FIRST:
            return 'PUSH_NULL_LOAD_GLOBAL', nameindex
        return 'LOAD_GLOBAL_PUSH_NULL', nameindex
    return instr.opname, nameindex

@_decodes('LOAD_ATTR')
def _decode_load_attr(instr, code):
    nameindex = code.co_names.index(instr.argval)
    if dis.stack_effect(instr.opcode, instr.arg) == 1:
        # 3.12+ flag bit: a method lookup for CALL.  The flow space pushes
        # the bound method and NULL, in the host's order.
        if NULL_GOES_FIRST:
            return 'PUSH_NULL_LOAD_ATTR', nameindex
        return 'LOAD_ATTR_PUSH_NULL', nameindex
    return instr.opname, nameindex


class HostInstruction(object):
    """A dis instruction with its normalized name and argument, and what
    the fusing passes need to know about the host instruction."""

    def __init__(self, instr, code):
        self.offset = instr.offset
        self.opname, self.oparg = _normalize(instr, code)
        self.host = instr

    def stack_effect(self):
        return dis.stack_effect(self.host.opcode, self.host.arg)

    def is_host(self, opname, arg=None):
        return (self.host.opname == opname and
                (arg is None or self.host.arg == arg))

    def replace(self, opname, oparg=0):
        self.opname = opname
        self.oparg = oparg


# ____________________________________________________________
# Fusing instruction sequences

def _operands_start(instrs, index, count, jump_targets):
    """Index of the first instruction computing the 'count' values that
    instrs[index] consumes, or None if they are not straight-line code."""
    depth = 0
    i = index
    while depth < count:
        i -= 1
        if i < 0:
            return None
        instr = instrs[i]
        if instr.host.opcode in JUMP_OPCODES or instr.offset in jump_targets:
            return None
        depth += instr.stack_effect()
    if depth != count:
        return None
    return i


# Python 3.12+ compiles del x[a:b], and 3.14 also x[a:b], to a
# BUILD_SLICE that the next instruction consumes.  RPython has no slice
# objects, so the pair decodes as the slice operation of Python 2.
_SLICE_OPERATIONS = {
    ('BINARY_SUBSCR', 0): 'SLICE_3',
    ('BINARY_OP', '[]'): 'SLICE_3',
    ('STORE_SUBSCR', 0): 'STORE_SLICE_3',
    ('DELETE_SUBSCR', 0): 'DELETE_SLICE_3',
}

def _fuse_slice(instrs, i, jump_targets):
    instr = instrs[i]
    if instr.is_host('BUILD_SLICE', 2) and i + 1 < len(instrs):
        following = instrs[i + 1]
        opname = _SLICE_OPERATIONS.get((following.opname, following.oparg))
        if opname is not None:
            instr.replace('NOP')
            following.replace(opname)

def _fuse_constant_list(instrs, i, jump_targets):
    # [1, 2, 3] is BUILD_LIST 0, LOAD_CONST (1, 2, 3), LIST_EXTEND 1
    if (instrs[i].is_host('LIST_EXTEND', 1) and i >= 2 and
            instrs[i - 1].is_host('LOAD_CONST') and
            instrs[i - 2].is_host('BUILD_LIST', 0) and
            instrs[i - 1].offset not in jump_targets and
            instrs[i].offset not in jump_targets):
        instrs[i].replace('BUILD_LIST_FROM_CONST', instrs[i - 1].oparg)
        instrs[i - 1].replace('NOP')
        instrs[i - 2].replace('NOP')

def _fuse_keyword_names(instrs, i, jump_targets):
    # 3.12: KW_NAMES sets the keyword names of the CALL that follows it.
    # Load them instead, which is how CALL_KW of 3.13+ expects them.
    instr = instrs[i]
    if instr.is_host('KW_NAMES'):
        instr.replace('LOAD_CONST', instr.oparg)
        assert instrs[i + 1].opname == 'CALL'
        instrs[i + 1].replace('CALL_KW', instrs[i + 1].oparg)

def _fuse_star_call(instrs, i, jump_targets):
    """f(a, *args, k=v) builds a list, extends it with args, converts it
    to a tuple, builds a dict of the keywords and calls
    CALL_FUNCTION_EX.  RPython has a fixed number of arguments and
    keywords, so the builders become NOPs that leave the values on the
    stack, and CALL_FUNCTION_EX gets their number:
    (positional count, keyword count or None, whether there is a
    keyword slot).  Anything else stays as it is, and fails where the
    instructions find a list or dict that they cannot unpack.
    """
    call = instrs[i]
    if not call.is_host('CALL_FUNCTION_EX'):
        return
    # the callable, NULL or self, the arguments and on 3.14 or with
    # keywords, their dict or NULL
    has_kwslot = 1 - call.stack_effect() == 4
    n_keywords = None
    star_end = i - 1
    if has_kwslot:
        builder = instrs[i - 1]
        if builder.is_host('BUILD_MAP') and builder.offset not in jump_targets:
            start = _operands_start(instrs, i - 1, 2 * builder.oparg,
                                    jump_targets)
            if start is not None:
                n_keywords = builder.oparg
                builder.replace('NOP')
                star_end = start - 1
        else:
            start = _operands_start(instrs, i, 1, jump_targets)
            if start is None:
                return
            star_end = start - 1
    n_positional = 0
    if (star_end >= 1 and
            instrs[star_end].is_host('CALL_INTRINSIC_1') and
            instrs[star_end].host.argrepr == 'INTRINSIC_LIST_TO_TUPLE' and
            instrs[star_end - 1].is_host('LIST_EXTEND', 1)):
        extend = star_end - 1
        start = _operands_start(instrs, extend, 1, jump_targets)
        if (start is not None and start >= 1 and
                instrs[start - 1].is_host('BUILD_LIST') and
                instrs[start].offset not in jump_targets):
            n_positional = instrs[start - 1].oparg
            for j in (start - 1, extend, star_end):
                instrs[j].replace('NOP')
    call.replace('CALL_FUNCTION_EX', (n_positional, n_keywords, has_kwslot))

def _fuse_dict_update(instrs, i, jump_targets):
    # 3.12+ build a dict display of more than 16 pairs as an empty dict,
    # MAP_ADD 1 for each of the first pairs, and BUILD_MAP n with
    # DICT_UPDATE 1 for each group after them.  A DICT_UPDATE of a dict it
    # did not just build is {**d}, which stays unsupported.
    if (instrs[i].is_host('DICT_UPDATE', 1) and i >= 1 and
            instrs[i - 1].is_host('BUILD_MAP') and
            instrs[i - 1].offset not in jump_targets and
            instrs[i].offset not in jump_targets):
        instrs[i].replace('STORE_MAP_ITEMS', instrs[i - 1].oparg)
        instrs[i - 1].replace('NOP')

def _fuse_iterated_display(instrs, i, jump_targets):
    # for x in [a, b] and [... for x in [a, b]]: Python 3 builds the list
    # display that a loop iterates as a tuple, or loads it as a constant
    # tuple.  RPython iterates lists, not tuples, so build the list that
    # Python 2 built.
    if (instrs[i].is_host('GET_ITER') and i >= 1 and
            instrs[i - 1].offset not in jump_targets and
            instrs[i].offset not in jump_targets):
        display = instrs[i - 1]
        if display.is_host('BUILD_TUPLE'):
            display.replace('BUILD_LIST', display.oparg)
        elif (display.is_host('LOAD_CONST') and
                type(display.host.argval) is tuple):
            display.replace('BUILD_LIST_FROM_CONST', display.oparg)

def _fuse_conversion(instrs, i, jump_targets):
    # 3.13+: CONVERT_VALUE already makes the string that FORMAT_SIMPLE
    # formats
    if (instrs[i].is_host('CONVERT_VALUE') and i + 1 < len(instrs) and
            instrs[i + 1].is_host('FORMAT_SIMPLE') and
            instrs[i + 1].offset not in jump_targets):
        instrs[i + 1].replace('NOP')

_FUSING_PASSES = [_fuse_slice, _fuse_constant_list, _fuse_keyword_names,
                  _fuse_star_call, _fuse_dict_update,
                  _fuse_iterated_display, _fuse_conversion]


# opcodes that can end an exception handler that only cleans up before
# RERAISE
_CLEANUP_OPNAMES = frozenset(['NOP', 'COPY', 'SWAP', 'POP_TOP', 'POP_EXCEPT',
                              'LOAD_CONST', 'LOAD_COMMON_CONSTANT',
                              'STORE_FAST', 'DELETE_FAST'])


class Py3Decoder(Decoder):
    """Decoder for the bytecode of CPython 3.12 and later."""

    opcodes = {}    # filled by @decodes below

    def __init__(self, code):
        Decoder.__init__(self, code)
        self.host_instructions, self.prefixes = self._read_host()

    def _read_host(self):
        instrs = []
        prefixes = []   # offsets of EXTENDED_ARG prefixes
        for instr in dis.get_instructions(self.code):
            if instr.opname == 'EXTENDED_ARG':
                # dis already folded the prefix into the argument of the
                # instruction that follows; jumps may still target it
                prefixes.append(instr.offset)
                continue
            instrs.append(HostInstruction(instr, self.code))
        jump_targets = set(instr.host.argval for instr in instrs
                           if instr.host.opcode in JUMP_OPCODES)
        jump_targets.update(entry.target for entry in self._host_entries())
        for prefix in prefixes:
            if prefix in jump_targets:
                jump_targets.add(self._prefixed(instrs, prefix))
        for fuse in _FUSING_PASSES:
            for i in range(len(instrs)):
                fuse(instrs, i, jump_targets)
        return instrs, prefixes

    @staticmethod
    def _prefixed(instrs, prefix):
        """The offset of the instruction that the EXTENDED_ARG at 'prefix'
        belongs to"""
        for instr in instrs:
            if instr.offset > prefix:
                return instr.offset
        raise BytecodeCorruption("EXTENDED_ARG at the end of the code")

    def _host_entries(self):
        return getattr(dis.Bytecode(self.code), 'exception_entries', ())

    def read(self):
        """Yield (offset, normalized opname, oparg) for each host
        instruction.  EXTENDED_ARG prefixes come as NOPs, which decode to
        no instruction: a jump to one lands on what it prefixes."""
        items = [(offset, 'NOP', 0) for offset in self.prefixes]
        items += [(instr.offset, instr.opname, instr.oparg)
                  for instr in self.host_instructions]
        items.sort(key=lambda item: item[0])
        return items

    def linetable(self):
        # co_lnotab is deprecated since Python 3.12 and gone in 3.15
        firstlineno = self.code.co_firstlineno
        starts = []
        for start, end, line in self.code.co_lines():
            if line is None:
                line = firstlineno
            if starts and starts[-1][1] == line:
                continue
            starts.append((start, line))
        if not starts or starts[0][0] != 0:
            starts.insert(0, (0, firstlineno))
        return LineTable(firstlineno, starts)

    def exceptiontable(self):
        names = dict((instr.offset, instr.opname)
                     for instr in self.host_instructions)
        offsets = sorted(names)
        host_entries = self._host_entries()

        def handler(offset):
            for entry in host_entries:
                if entry.start <= offset < entry.end:
                    return entry
            return None

        def cleanup_reraise(offset):
            """The offset of the RERAISE ending the handler at 'offset', if
            the handler does nothing else than clean up"""
            for offset in offsets[bisect_left(offsets, offset):]:
                if names[offset] == 'RERAISE':
                    return offset
                if names[offset] not in _CLEANUP_OPNAMES:
                    return None
            return None

        def catches(entry):
            # Python 3.11+ cleans up after comprehensions and 'except ... as'
            # in handlers of their own.  Counting those would make the flow
            # space catch implicit exceptions that Python 2 hosts do not.
            reraise = cleanup_reraise(entry.target)
            if reraise is None:
                return True
            outer = handler(reraise)
            return outer is not None and catches(outer)

        entries = []
        for entry in host_entries:
            try:
                target = self.offset2pos[entry.target]
            except KeyError:
                raise BytecodeCorruption("exception handler inside an "
                                         "instruction")
            entries.append((entry.start, entry.end, target, entry.depth,
                            entry.lasti, catches(entry)))
        return ExceptionTable(tuple(entries))


def decodes(*names):
    """Register the decorated function in Py3Decoder.opcodes."""
    def register(func):
        for name in names:
            Py3Decoder.opcodes[name] = func
        return func
    return register

def no_operand(cls):
    """Decoder for opcodes whose oparg is ignored."""
    return lambda decoder, oparg: [cls()]

def with_oparg(cls):
    """Decoder for opcodes whose oparg is the operand of the instruction."""
    return lambda decoder, oparg: [cls(oparg)]

def with_name(cls):
    """Decoder for opcodes whose oparg is an index in co_names."""
    return lambda decoder, oparg: [cls(decoder.code.co_names[oparg])]

def register_all(table, make_decoder):
    for name, value in table.items():
        decodes(name)(make_decoder(value))

def nothing(decoder, oparg):
    return []

# ____________________________________________________________
# Interpreter bookkeeping

# TO_BOOL: its consumers, POP_JUMP_IF_* and UNARY_NOT, take the truth value
# themselves.  The rest is bookkeeping of the interpreter; the flow space
# takes the free variables from the function's closure (see LoadDeref).
decodes('NOP', 'RESUME', 'NOT_TAKEN', 'COPY_FREE_VARS', 'TO_BOOL')(nothing)

# ____________________________________________________________
# Variables, names and constants

register_all({
    'LOAD_FAST': I.LoadFast,
    'LOAD_FAST_CHECK': I.LoadFast,
    'LOAD_FAST_BORROW': I.LoadFast,
    'LOAD_FAST_AND_CLEAR': I.LoadFastAndClear,
    'STORE_FAST': I.StoreFast,
    'DELETE_FAST': I.DeleteFast,
    'LOAD_DEREF': I.LoadDeref,
}, with_oparg)

@decodes('LOAD_FAST_LOAD_FAST', 'LOAD_FAST_BORROW_LOAD_FAST_BORROW')
def decode_load_fast_load_fast(decoder, oparg):
    first, second = oparg
    return [I.LoadFast(first), I.LoadFast(second)]

@decodes('STORE_FAST_LOAD_FAST')
def decode_store_fast_load_fast(decoder, oparg):
    store, load = oparg
    return [I.StoreFast(store), I.LoadFast(load)]

@decodes('STORE_FAST_STORE_FAST')
def decode_store_fast_store_fast(decoder, oparg):
    first, second = oparg
    return [I.StoreFast(first), I.StoreFast(second)]

register_all({
    'LOAD_GLOBAL': I.LoadGlobal,
    'LOAD_NAME': I.LoadGlobal,
    'LOAD_ATTR': I.LoadAttr,
    'STORE_ATTR': I.StoreAttr,
    'IMPORT_NAME': I.ImportName,
    'IMPORT_FROM': I.ImportFrom,
}, with_name)

@decodes('PUSH_NULL_LOAD_GLOBAL')
def decode_push_null_load_global(decoder, oparg):
    return [I.PushNull(), I.LoadGlobal(decoder.code.co_names[oparg])]

@decodes('LOAD_GLOBAL_PUSH_NULL')
def decode_load_global_push_null(decoder, oparg):
    return [I.LoadGlobal(decoder.code.co_names[oparg]), I.PushNull()]

@decodes('PUSH_NULL_LOAD_ATTR')
def decode_push_null_load_attr(decoder, oparg):
    return [I.LoadAttr(decoder.code.co_names[oparg]), I.PushNull(),
            I.Swap(2)]

@decodes('LOAD_ATTR_PUSH_NULL')
def decode_load_attr_push_null(decoder, oparg):
    return [I.LoadAttr(decoder.code.co_names[oparg]), I.PushNull()]

@decodes('LOAD_CONST')
def decode_load_const(decoder, oparg):
    return [I.LoadConst(decoder.code.co_consts[oparg])]

decodes('LOAD_SMALL_INT', 'LOAD_COMMON_CONSTANT')(with_oparg(I.LoadConst))
decodes('LOAD_ASSERTION_ERROR')(
    lambda decoder, oparg: [I.LoadConst(AssertionError)])

@decodes('RETURN_CONST')
def decode_return_const(decoder, oparg):
    return [I.LoadConst(decoder.code.co_consts[oparg]), I.ReturnValue()]

@decodes('STORE_GLOBAL')
def decode_store_global(decoder, oparg):
    return [I.Unsupported("Attempting to modify global variable  %r."
                          % (decoder.code.co_names[oparg],))]

# ____________________________________________________________
# Stack manipulation

decodes('POP_TOP')(no_operand(I.PopTop))
decodes('PUSH_NULL')(no_operand(I.PushNull))
decodes('COPY')(with_oparg(I.Copy))
decodes('SWAP')(with_oparg(I.Swap))

# ____________________________________________________________
# Operators

register_all({
    'UNARY_NEGATIVE': op.neg,
    'UNARY_INVERT': op.invert,
}, lambda operation: lambda decoder, oparg: [I.UnaryOp(operation)])

decodes('UNARY_NOT')(no_operand(I.UnaryNot))

# BINARY_OP of Python 3.11+, by the operator dis names in its argument
BINARY_OPERATORS = {
    '+': op.add, '-': op.sub, '*': op.mul, '/': op.truediv,
    '//': op.floordiv, '%': op.mod, '<<': op.lshift, '>>': op.rshift,
    '&': op.and_, '|': op.or_, '^': op.xor,
    '+=': op.inplace_add, '-=': op.inplace_sub, '*=': op.inplace_mul,
    '/=': op.inplace_truediv, '//=': op.inplace_floordiv,
    '%=': op.inplace_mod, '<<=': op.inplace_lshift,
    '>>=': op.inplace_rshift, '&=': op.inplace_and, '|=': op.inplace_or,
    '^=': op.inplace_xor,
}

UNSUPPORTED_OPERATORS = {
    '**': 'a ** b', '**=': 'a **= b', '@': 'a @ b', '@=': 'a @= b',
}

@decodes('BINARY_OP')
def decode_binary_op(decoder, operator):
    if operator == '[]':
        return [I.Subscript()]
    if operator in UNSUPPORTED_OPERATORS:
        return [I.Unsupported("%s is not RPython"
                              % (UNSUPPORTED_OPERATORS[operator],))]
    return [I.BinaryOp(BINARY_OPERATORS[operator])]

decodes('BINARY_SUBSCR')(no_operand(I.Subscript))

COMPARE_OPS = ['lt', 'le', 'eq', 'ne', 'gt', 'ge']

@decodes('COMPARE_OP')
def decode_compare_op(decoder, oparg):
    if not 0 <= oparg < len(COMPARE_OPS):
        raise BytecodeCorruption("bad COMPARE_OP %d" % (oparg,))
    return [I.Compare(COMPARE_OPS[oparg])]

@decodes('IS_OP')
def decode_is_op(decoder, invert):
    return [I.Compare('is_not' if invert else 'is')]

@decodes('CONTAINS_OP')
def decode_contains_op(decoder, invert):
    return [I.Compare('not_in' if invert else 'in')]

@decodes('CALL_INTRINSIC_1')
def decode_call_intrinsic_1(decoder, name):
    if name == 'INTRINSIC_UNARY_POSITIVE':
        return [I.UnaryOp(op.pos)]
    if name == 'INTRINSIC_LIST_TO_TUPLE':
        return [I.Unsupported("tuple(list) is not RPython")]
    return [I.Unsupported("%s is not RPython" % (name,))]

# ____________________________________________________________
# Containers and slices

register_all({
    'BUILD_TUPLE': I.BuildTuple,
    'BUILD_LIST': I.BuildList,
    'LIST_APPEND': I.ListAppend,
    'LIST_EXTEND': I.ListExtend,
    'UNPACK_SEQUENCE': I.UnpackSequence,
    'BUILD_MAP': I.BuildMapFromItems,
    'BUILD_CONST_KEY_MAP': I.BuildConstKeyMap,
}, with_oparg)

register_all({
    'STORE_SUBSCR': I.StoreSubscr,
    'DELETE_SUBSCR': I.DeleteSubscr,
}, no_operand)

@decodes('BUILD_LIST_FROM_CONST')
def decode_build_list_from_const(decoder, constindex):
    values = decoder.code.co_consts[constindex]
    return [I.LoadConst(value) for value in values] + [
        I.BuildList(len(values))]

@decodes('BUILD_SLICE')
def decode_build_slice(decoder, oparg):
    if oparg not in (2, 3):
        raise BytecodeCorruption("bad BUILD_SLICE %d" % (oparg,))
    return [I.BuildSlice(oparg == 3)]

# x[a:b] with both bounds on the stack: BINARY_SLICE and STORE_SLICE of
# 3.12+, or the fused BUILD_SLICE (see _fuse_slice)
decodes('SLICE_3', 'BINARY_SLICE')(
    lambda decoder, oparg: [I.GetSlice(True, True)])
decodes('STORE_SLICE_3', 'STORE_SLICE')(
    lambda decoder, oparg: [I.StoreSlice(True, True)])
decodes('DELETE_SLICE_3')(
    lambda decoder, oparg: [I.DeleteSlice(True, True)])

@decodes('MAP_ADD')
def decode_map_add(decoder, depth):
    # a comprehension's MAP_ADD has its iterator between the pair and the
    # dict; a dict display's has the dict right below (see
    # _fuse_dict_update)
    if depth == 1:
        return [I.StoreMapItems(1)]
    return [I.Unsupported("dict comprehensions is not RPython")]

decodes('STORE_MAP_ITEMS')(
    lambda decoder, count: [I.StoreMapItems(count)])

decodes('DICT_MERGE', 'DICT_UPDATE')(
    lambda decoder, oparg: [I.Unsupported("Dict-unpacking is not RPython")])

# ____________________________________________________________
# f-strings, and '%s' % x, which the compiler turns into one since 3.12

# the conversions of FORMAT_VALUE (3.12) and CONVERT_VALUE (3.13+)
CONVERSION_STR = 1
CONVERSION_REPR = 2
CONVERSION_ASCII = 3

def convert_value(conversion):
    if conversion == CONVERSION_REPR:
        return [I.UnaryOp(op.repr)]
    if conversion == CONVERSION_ASCII:
        return [I.Unsupported("ascii() is not RPython")]
    return [I.UnaryOp(op.str)]

@decodes('FORMAT_VALUE')
def decode_format_value(decoder, flags):
    # 3.12: the conversion and whether a format spec is on the stack
    if flags & 0x04:
        return [I.Unsupported("format specs in f-strings are not RPython")]
    return convert_value(flags & 0x03)

decodes('CONVERT_VALUE')(lambda decoder, conversion:
                         convert_value(conversion))
decodes('FORMAT_SIMPLE')(lambda decoder, oparg: [I.UnaryOp(op.str)])
decodes('BUILD_STRING')(with_oparg(I.BuildString))

# ____________________________________________________________
# Calls and functions

decodes('CALL')(lambda decoder, oparg: [I.Call(oparg)])
decodes('CALL_KW')(lambda decoder, oparg: [I.CallKw(oparg)])

@decodes('CALL_FUNCTION_EX')
def decode_call_function_ex(decoder, shape):
    # see _fuse_star_call
    n_positional, n_keywords, has_kwslot = shape
    return [I.CallEx(n_positional, n_keywords, has_kwslot)]

decodes('MAKE_FUNCTION')(with_oparg(I.MakeFunction))
decodes('MAKE_FUNCTION_FLAGS')(with_oparg(I.MakeFunctionFlags))
decodes('SET_FUNCTION_ATTRIBUTE')(with_oparg(I.SetFunctionAttribute))

# ____________________________________________________________
# Control flow

register_all({
    'JUMP_FORWARD': I.Jump,
    'JUMP_BACKWARD': I.Jump,
    'JUMP_BACKWARD_NO_INTERRUPT': I.Jump,
    'JUMP_ABSOLUTE': I.Jump,
    'FOR_ITER': I.ForIter,
    'RAISE_VARARGS': I.Py3Raise,
    'RERAISE': I.Reraise,
}, with_oparg)

register_all({
    'GET_ITER': I.GetIter,
    'RETURN_VALUE': I.ReturnValue,
    'YIELD_VALUE': I.YieldValue,
    'PUSH_EXC_INFO': I.PushExcInfo,
    'POP_EXCEPT': I.PopExcept,
    'CHECK_EXC_MATCH': I.CheckExcMatch,
    'BEFORE_WITH': I.BeforeWith,
}, no_operand)

def conditional_jump(cls, cond):
    return lambda decoder, oparg: [cls(cond, oparg)]

decodes('POP_JUMP_IF_FALSE')(conditional_jump(I.PopJumpIf, False))
decodes('POP_JUMP_IF_TRUE')(conditional_jump(I.PopJumpIf, True))
decodes('POP_JUMP_IF_NONE')(conditional_jump(I.PopJumpIfNone, True))
decodes('POP_JUMP_IF_NOT_NONE')(conditional_jump(I.PopJumpIfNone, False))

@decodes('GET_ITER_PUSH_NULL')
def decode_get_iter_push_null(decoder, oparg):
    # 3.15 keeps an index next to the iterator of a list or tuple; the
    # flow space always iterates with next()
    return [I.GetIter(), I.PushNull()]

@decodes('FOR_ITER_TO_END_FOR')
def decode_for_iter_to_end_for(decoder, target_and_depth):
    target, depth = target_and_depth
    return [I.ForIterToEndFor(target, depth)]

@decodes('END_FOR', 'POP_ITER')
def decode_pops(decoder, count):
    return [I.PopTop() for _ in range(count)]

@decodes('RETURN_GENERATOR')
def decode_return_generator(decoder, oparg):
    # the generator object, which POP_TOP drops again
    return [I.LoadConst(None)]

@decodes('LOAD_SPECIAL')
def decode_load_special(decoder, name):
    # the bound method and NULL, as LOAD_ATTR_PUSH_NULL
    return [I.LoadAttr(name), I.PushNull()]

decodes('WITH_EXCEPT_START')(with_oparg(I.WithExceptStart))

# ____________________________________________________________
# Not RPython

def unsupported(what):
    return lambda decoder, oparg: [
        I.Unsupported("%s is not RPython" % (what,))]

register_all({
    'LOAD_BUILD_CLASS': 'defining classes inside functions',
    'LOAD_LOCALS': 'locals()',
    'LOAD_FROM_DICT_OR_GLOBALS': 'class bodies',
    'LOAD_FROM_DICT_OR_DEREF': 'class bodies',
    'STORE_NAME': 'modifying globals',
    'DELETE_GLOBAL': 'modifying globals',
    'DELETE_NAME': 'modifying globals',
    'DELETE_ATTR': 'deleting attributes',
    'IMPORT_STAR': 'import *',
    'SETUP_ANNOTATIONS': 'variable annotations outside functions',
    'LOAD_SUPER_ATTR': 'super()',
    'MAKE_CELL': 'closures',
    'LOAD_CLOSURE': 'closures',
    'STORE_DEREF': 'closures',
    'DELETE_DEREF': 'closures',
    'UNPACK_EX': 'starred assignment',
    'BUILD_SET': 'building sets',
    'SET_ADD': 'set comprehensions',
    'SET_UPDATE': 'set displays',
    'FORMAT_WITH_SPEC': 'format specs in f-strings',
    'BUILD_INTERPOLATION': 't-strings',
    'BUILD_TEMPLATE': 't-strings',
    'GET_LEN': 'match',
    'MATCH_CLASS': 'match',
    'MATCH_KEYS': 'match',
    'MATCH_MAPPING': 'match',
    'MATCH_SEQUENCE': 'match',
    'CHECK_EG_MATCH': 'except*',
    'CALL_INTRINSIC_2': 'exception groups and type parameters',
    'GET_YIELD_FROM_ITER': 'yield from',
    'SEND': 'yield from',
    'END_SEND': 'yield from',
    'CLEANUP_THROW': 'yield from',
    'GET_AWAITABLE': 'async',
    'GET_AITER': 'async',
    'GET_ANEXT': 'async',
    'END_ASYNC_FOR': 'async',
    'BEFORE_ASYNC_WITH': 'async',
}, unsupported)
