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

from rpython.flowspace import instr as I
from rpython.flowspace.bytecode import BytecodeCorruption, LineTable
from rpython.flowspace.decoder import Decoder
from rpython.flowspace.operation import op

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

@_decodes('LOAD_DEREF', 'STORE_DEREF', 'DELETE_DEREF', 'LOAD_CLOSURE')
def _decode_free_variable(instr, code):
    # Python 3.11+ numbers these across locals, cells and free variables.
    # RPython functions have no cell variables, so an index into
    # co_freevars means the same on every host.
    return instr.opname, code.co_freevars.index(instr.argval)


class HostInstruction(object):
    """A dis instruction with its normalized name and argument"""

    def __init__(self, instr, code):
        self.offset = instr.offset
        self.opname, self.oparg = _normalize(instr, code)
        self.host = instr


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
        return instrs, prefixes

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

# interpreter bookkeeping of CPython 3.11+: the flow space takes the free
# variables from the function's closure (see LoadDeref)
decodes('NOP', 'RESUME', 'NOT_TAKEN', 'COPY_FREE_VARS')(nothing)

# ____________________________________________________________
# Variables, names and constants

register_all({
    'LOAD_FAST': I.LoadFast,
    'LOAD_FAST_CHECK': I.LoadFast,
    'LOAD_FAST_BORROW': I.LoadFast,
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
    'LOAD_NAME': I.LoadGlobal,
    'STORE_ATTR': I.StoreAttr,
    'IMPORT_NAME': I.ImportName,
    'IMPORT_FROM': I.ImportFrom,
}, with_name)

@decodes('LOAD_CONST')
def decode_load_const(decoder, oparg):
    return [I.LoadConst(decoder.code.co_consts[oparg])]

decodes('LOAD_SMALL_INT')(with_oparg(I.LoadConst))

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

# ____________________________________________________________
# Containers and slices

register_all({
    'BUILD_TUPLE': I.BuildTuple,
    'BUILD_LIST': I.BuildList,
    'LIST_APPEND': I.ListAppend,
    'UNPACK_SEQUENCE': I.UnpackSequence,
}, with_oparg)

register_all({
    'STORE_SUBSCR': I.StoreSubscr,
    'DELETE_SUBSCR': I.DeleteSubscr,
}, no_operand)

@decodes('BUILD_SLICE')
def decode_build_slice(decoder, oparg):
    if oparg not in (2, 3):
        raise BytecodeCorruption("bad BUILD_SLICE %d" % (oparg,))
    return [I.BuildSlice(oparg == 3)]

# ____________________________________________________________
# Calls and functions

decodes('MAKE_FUNCTION')(with_oparg(I.MakeFunction))

# ____________________________________________________________
# Control flow

register_all({
    'JUMP_FORWARD': I.Jump,
    'JUMP_ABSOLUTE': I.Jump,
}, with_oparg)

register_all({
    'GET_ITER': I.GetIter,
    'RETURN_VALUE': I.ReturnValue,
    'YIELD_VALUE': I.YieldValue,
}, no_operand)

def conditional_jump(cls, cond):
    return lambda decoder, oparg: [cls(cond, oparg)]

decodes('POP_JUMP_IF_FALSE')(conditional_jump(I.PopJumpIf, False))
decodes('POP_JUMP_IF_TRUE')(conditional_jump(I.PopJumpIf, True))

# ____________________________________________________________
# Not RPython

def unsupported(what):
    return lambda decoder, oparg: [
        I.Unsupported("%s is not RPython" % (what,))]

register_all({
    'LOAD_LOCALS': 'locals()',
    'STORE_NAME': 'modifying globals',
    'DELETE_GLOBAL': 'modifying globals',
    'DELETE_NAME': 'modifying globals',
    'DELETE_ATTR': 'deleting attributes',
    'IMPORT_STAR': 'import *',
    'LOAD_CLOSURE': 'closures',
    'STORE_DEREF': 'closures',
    'BUILD_SET': 'building sets',
    'SET_ADD': 'set comprehensions',
    'MAP_ADD': 'dict comprehensions',
}, unsupported)
