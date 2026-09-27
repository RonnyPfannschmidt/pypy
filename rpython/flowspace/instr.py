"""
The instructions that the flow space interprets.

A decoder translates a host code object into a list of these instructions
(see bytecode.FlowCode). Operands are fully resolved and jump targets are
positions in the instruction list. Each instruction implements eval(ctx),
which runs it on a FlowContext and returns the position of the next
instruction, or None to continue with the following one.
"""
from rpython.flowspace.model import Constant, Variable, const
from rpython.flowspace.operation import op
from rpython.flowspace.specialcase import (
    rpython_print_item, rpython_print_newline)
from rpython.flowspace.flowcontext import (
    FlowingError, Return, Raise, Break, Continue, FlowSignal,
    LoopBlock, ExceptBlock, IterBlock, IterToEndForBlock, FinallyBlock,
    WithBlock)

w_None = const(None)


class Instr(object):
    offset = -1     # offset of the host instruction this was decoded from

    def eval(self, ctx):
        raise NotImplementedError

    def _operands(self):
        return [(k, v) for k, v in sorted(self.__dict__.items())
                if k != 'offset']

    def __eq__(self, other):
        return (type(self) is type(other) and
                self._operands() == other._operands())

    def __ne__(self, other):
        return not (self == other)

    def __repr__(self):
        return '%s(%s)' % (type(self).__name__, ', '.join(
            '%s=%r' % item for item in self._operands()))


class JumpInstr(Instr):
    """An instruction with a 'target' position."""
    def __init__(self, target):
        self.target = target


class Unsupported(Instr):
    def __init__(self, message):
        self.message = message

    def eval(self, ctx):
        raise FlowingError(self.message)


# ____________________________________________________________
# Stack manipulation

class PopTop(Instr):
    def eval(self, ctx):
        ctx.popvalue()


class Copy(Instr):
    """Push a copy of the n-th item from the top (n=1 is the top)."""
    def __init__(self, n):
        self.n = n

    def eval(self, ctx):
        ctx.pushvalue(ctx.peekvalue(self.n - 1))


class Swap(Instr):
    """Swap the top item with the n-th item from the top."""
    def __init__(self, n):
        self.n = n

    def eval(self, ctx):
        w_top = ctx.peekvalue()
        ctx.settopvalue(ctx.peekvalue(self.n - 1))
        ctx.settopvalue(w_top, self.n - 1)


class PushNull(Instr):
    """The NULL of the Python 3.11+ calling convention, see Call"""
    def eval(self, ctx):
        ctx.pushvalue(None)


# ____________________________________________________________
# Variables and names

class LoadFast(Instr):
    def __init__(self, index):
        self.index = index

    def eval(self, ctx):
        w_value = ctx.locals_w[self.index]
        if w_value is None:
            raise FlowingError("Local variable referenced before assignment")
        ctx.pushvalue(w_value)


class LoadFastAndClear(Instr):
    """Python 3.12+ inlined comprehensions save their variable, which may
    be unbound (NULL), and StoreFast restores it afterwards"""
    def __init__(self, index):
        self.index = index

    def eval(self, ctx):
        ctx.pushvalue(ctx.locals_w[self.index])
        ctx.locals_w = ctx.locals_w[:]
        ctx.locals_w[self.index] = None


class StoreFast(Instr):
    def __init__(self, index):
        self.index = index

    def eval(self, ctx):
        w_newvalue = ctx.popvalue()
        if w_newvalue is None:
            # the NULL of LoadFastAndClear
            ctx.locals_w = ctx.locals_w[:]
            ctx.locals_w[self.index] = None
            return
        if isinstance(w_newvalue, Raise):
            # except ... as name: of an exception table handler
            w_newvalue = w_newvalue.w_exc.w_value
        ctx.locals_w = ctx.locals_w[:]
        ctx.locals_w[self.index] = w_newvalue
        if isinstance(w_newvalue, Variable):
            w_newvalue.rename(ctx.code.varnames[self.index])


class DeleteFast(Instr):
    def __init__(self, index):
        self.index = index

    def eval(self, ctx):
        if ctx.locals_w[self.index] is None:
            varname = ctx.code.varnames[self.index]
            message = "local variable '%s' referenced before assignment"
            raise UnboundLocalError(message, varname)
        ctx.locals_w = ctx.locals_w[:]
        ctx.locals_w[self.index] = None


class LoadConst(Instr):
    def __init__(self, value):
        self.value = value

    def eval(self, ctx):
        ctx.pushvalue(const(self.value))


class LoadGlobal(Instr):
    def __init__(self, name):
        self.name = name

    def eval(self, ctx):
        ctx.pushvalue(ctx.find_global(ctx.w_globals, self.name))


class LoadDeref(Instr):
    def __init__(self, index):
        self.index = index

    def eval(self, ctx):
        cell = ctx.closure[self.index]
        try:
            content = cell.cell_contents
        except ValueError:
            name = ctx.code.freevars[self.index]
            raise FlowingError("Undefined closure variable '%s'" % name)
        ctx.pushvalue(const(content))


class LoadAttr(Instr):
    def __init__(self, name):
        self.name = name

    def eval(self, ctx):
        w_obj = ctx.popvalue()
        w_value = op.getattr(w_obj, Constant(self.name)).eval(ctx)
        ctx.pushvalue(w_value)


class StoreAttr(Instr):
    def __init__(self, name):
        self.name = name

    def eval(self, ctx):
        w_obj = ctx.popvalue()
        w_newvalue = ctx.popvalue()
        op.setattr(w_obj, Constant(self.name), w_newvalue).eval(ctx)


class ImportName(Instr):
    def __init__(self, name):
        self.name = name

    def eval(self, ctx):
        glob = ctx.w_globals.value
        fromlist = ctx.popvalue().value
        level = ctx.popvalue().value
        w_obj = ctx.import_name(self.name, glob, None, fromlist, level)
        ctx.pushvalue(w_obj)


class ImportFrom(Instr):
    def __init__(self, name):
        self.name = name

    def eval(self, ctx):
        w_module = ctx.peekvalue()
        ctx.pushvalue(ctx.import_from(w_module, Constant(self.name)))


# ____________________________________________________________
# Operators

class UnaryOp(Instr):
    def __init__(self, operation):
        self.operation = operation

    def eval(self, ctx):
        w_1 = ctx.popvalue()
        ctx.pushvalue(self.operation(w_1).eval(ctx))


class UnaryNot(Instr):
    def eval(self, ctx):
        w_obj = ctx.popvalue()
        ctx.pushvalue(ctx.not_(w_obj))


class BinaryOp(Instr):
    def __init__(self, operation):
        self.operation = operation

    def eval(self, ctx):
        w_2 = ctx.popvalue()
        w_1 = ctx.popvalue()
        ctx.pushvalue(self.operation(w_1, w_2).eval(ctx))


class Compare(Instr):
    """'kind' names one of the FlowContext.cmp_* methods"""
    def __init__(self, kind):
        self.kind = kind

    def eval(self, ctx):
        w_2 = ctx.popvalue()
        w_1 = ctx.popvalue()
        ctx.pushvalue(ctx.compare(self.kind, w_1, w_2))


# ____________________________________________________________
# Containers

class BuildTuple(Instr):
    def __init__(self, count):
        self.count = count

    def eval(self, ctx):
        items = ctx.popvalues(self.count)
        ctx.pushvalue(op.newtuple(*items).eval(ctx))


class BuildList(Instr):
    def __init__(self, count):
        self.count = count

    def eval(self, ctx):
        items = ctx.popvalues(self.count)
        ctx.pushvalue(op.newlist(*items).eval(ctx))


class BuildListFromArg(Instr):
    def eval(self, ctx):
        last_val = ctx.popvalue()
        ctx.pushvalue(op.newlist().eval(ctx))
        ctx.pushvalue(last_val)


class BuildMap(Instr):
    def eval(self, ctx):
        ctx.pushvalue(op.newdict().eval(ctx))


class BuildSlice(Instr):
    def __init__(self, has_step):
        self.has_step = has_step

    def eval(self, ctx):
        w_step = ctx.popvalue() if self.has_step else w_None
        w_end = ctx.popvalue()
        w_start = ctx.popvalue()
        ctx.pushvalue(op.newslice(w_start, w_end, w_step).eval(ctx))


class ListAppend(Instr):
    """Append the top item to the list found 'depth' items below it."""
    def __init__(self, depth):
        self.depth = depth

    def eval(self, ctx):
        w_value = ctx.popvalue()
        w_list = ctx.peekvalue(self.depth - 1)
        w_append_meth = op.getattr(w_list, const('append')).eval(ctx)
        op.simple_call(w_append_meth, w_value).eval(ctx)


class BuildString(Instr):
    """Concatenate the 'count' strings on top of the stack"""
    def __init__(self, count):
        self.count = count

    def eval(self, ctx):
        pieces_w = ctx.popvalues(self.count)
        if not pieces_w:
            ctx.pushvalue(const(''))
            return
        w_result = pieces_w[0]
        for w_piece in pieces_w[1:]:
            w_result = op.add(w_result, w_piece).eval(ctx)
        ctx.pushvalue(w_result)


class ListExtend(Instr):
    """Extend the list found 'depth' items below the top with the top
    item"""
    def __init__(self, depth):
        self.depth = depth

    def eval(self, ctx):
        w_iterable = ctx.popvalue()
        w_list = ctx.peekvalue(self.depth - 1)
        w_extend = op.getattr(w_list, const('extend')).eval(ctx)
        op.simple_call(w_extend, w_iterable).eval(ctx)


def newdict(ctx, keys_w, values_w):
    w_dict = op.newdict().eval(ctx)
    for w_key, w_value in zip(keys_w, values_w):
        op.setitem(w_dict, w_key, w_value).eval(ctx)
    return w_dict


class BuildMapFromItems(Instr):
    """BUILD_MAP of Python 3: a dict of the 'count' key-value pairs on the
    stack.  Python 2's pushes an empty dict that STORE_MAP fills."""
    def __init__(self, count):
        self.count = count

    def eval(self, ctx):
        items = ctx.popvalues(2 * self.count)
        ctx.pushvalue(newdict(ctx, items[0::2], items[1::2]))


class BuildConstKeyMap(Instr):
    """A dict of 'count' values and the constant tuple of their keys"""
    def __init__(self, count):
        self.count = count

    def eval(self, ctx):
        w_keys = ctx.popvalue()
        values_w = ctx.popvalues(self.count)
        keys_w = [const(key) for key in w_keys.value]
        ctx.pushvalue(newdict(ctx, keys_w, values_w))


class StoreMap(Instr):
    def eval(self, ctx):
        w_key = ctx.popvalue()
        w_value = ctx.popvalue()
        w_dict = ctx.peekvalue()
        op.setitem(w_dict, w_key, w_value).eval(ctx)


class StoreMapItems(Instr):
    """Store the 'count' key-value pairs on the stack into the dict below
    them.  Python 3.12+ fill a dict display of more than 16 pairs this
    way: MAP_ADD 1 stores one pair, BUILD_MAP and DICT_UPDATE the rest."""
    def __init__(self, count):
        self.count = count

    def eval(self, ctx):
        items = ctx.popvalues(2 * self.count)
        w_dict = ctx.peekvalue()
        for w_key, w_value in zip(items[0::2], items[1::2]):
            op.setitem(w_dict, w_key, w_value).eval(ctx)


def constant_slice_bounds(w_index):
    """(w_start, w_stop) if w_index is a constant slice without a step.

    Python 3.14 loads constant slices such as x[1:] with LOAD_CONST
    instead of building them; they mean getslice() as before.
    """
    if isinstance(w_index, Constant) and type(w_index.value) is slice:
        s = w_index.value
        if s.step is None:
            return const(s.start), const(s.stop)
    return None


class Subscript(Instr):
    """obj[index] of Python 3, where the index may be a constant slice"""
    def eval(self, ctx):
        w_index = ctx.popvalue()
        w_obj = ctx.popvalue()
        bounds = constant_slice_bounds(w_index)
        if bounds is not None:
            w_result = op.getslice(w_obj, *bounds).eval(ctx)
        else:
            w_result = op.getitem(w_obj, w_index).eval(ctx)
        ctx.pushvalue(w_result)


class StoreSubscr(Instr):
    def eval(self, ctx):
        w_subscr = ctx.popvalue()
        w_obj = ctx.popvalue()
        w_newvalue = ctx.popvalue()
        bounds = constant_slice_bounds(w_subscr)
        if bounds is not None:
            op.setslice(w_obj, bounds[0], bounds[1], w_newvalue).eval(ctx)
        else:
            op.setitem(w_obj, w_subscr, w_newvalue).eval(ctx)


class DeleteSubscr(Instr):
    def eval(self, ctx):
        w_subscr = ctx.popvalue()
        w_obj = ctx.popvalue()
        bounds = constant_slice_bounds(w_subscr)
        if bounds is not None:
            op.delslice(w_obj, *bounds).eval(ctx)
        else:
            op.delitem(w_obj, w_subscr).eval(ctx)


class _SliceInstr(Instr):
    def __init__(self, has_start, has_stop):
        self.has_start = has_start
        self.has_stop = has_stop

    def pop_bounds(self, ctx):
        w_end = ctx.popvalue() if self.has_stop else w_None
        w_start = ctx.popvalue() if self.has_start else w_None
        return w_start, w_end


class GetSlice(_SliceInstr):
    def eval(self, ctx):
        w_start, w_end = self.pop_bounds(ctx)
        w_obj = ctx.popvalue()
        ctx.pushvalue(op.getslice(w_obj, w_start, w_end).eval(ctx))


class StoreSlice(_SliceInstr):
    def eval(self, ctx):
        w_start, w_end = self.pop_bounds(ctx)
        w_obj = ctx.popvalue()
        w_newvalue = ctx.popvalue()
        op.setslice(w_obj, w_start, w_end, w_newvalue).eval(ctx)


class DeleteSlice(_SliceInstr):
    def eval(self, ctx):
        w_start, w_end = self.pop_bounds(ctx)
        w_obj = ctx.popvalue()
        op.delslice(w_obj, w_start, w_end).eval(ctx)


class UnpackSequence(Instr):
    def __init__(self, count):
        self.count = count

    def eval(self, ctx):
        w_iterable = ctx.popvalue()
        items = ctx.unpack_sequence(w_iterable, self.count)
        for w_item in reversed(items):
            ctx.pushvalue(w_item)


# ____________________________________________________________
# Calls and functions

class Py2Call(Instr):
    """Call with keyword arguments passed as (name, value) pairs on the
    stack, above the positional arguments."""
    def __init__(self, nargs, nkeywords, has_star, has_starstar):
        self.nargs = nargs
        self.nkeywords = nkeywords
        self.has_star = has_star
        self.has_starstar = has_starstar

    def eval(self, ctx):
        w_starstar = ctx.popvalue() if self.has_starstar else None
        w_star = ctx.popvalue() if self.has_star else None
        if w_starstar is not None:
            raise FlowingError("Dict-unpacking is not RPython")
        keywords = {}
        for _ in range(self.nkeywords):
            w_value = ctx.popvalue()
            w_key = ctx.popvalue()
            keywords[w_key.value] = w_value
        arguments = ctx.popvalues(self.nargs)
        w_function = ctx.popvalue()
        ctx.pushvalue(ctx.call_function(w_function, arguments, keywords,
                                        w_star))


def pop_callable(ctx, arguments):
    """Pop the two values below the arguments of a Python 3.11+ call: the
    callable and NULL, in either order (PUSH_NULL goes first on 3.11 and
    3.12, second on 3.13+), or a method and its self."""
    w_second = ctx.popvalue()
    w_first = ctx.popvalue()
    if w_first is None:
        return w_second, arguments
    if w_second is None:
        return w_first, arguments
    return w_first, [w_second] + arguments


class Call(Instr):
    """CALL of Python 3.11+"""
    def __init__(self, nargs):
        self.nargs = nargs

    def call(self, ctx, keyword_names):
        arguments = ctx.popvalues(self.nargs)
        w_function, arguments = pop_callable(ctx, arguments)
        keywords = {}
        if keyword_names:
            n_positional = len(arguments) - len(keyword_names)
            keywords = dict(zip(keyword_names, arguments[n_positional:]))
            arguments = arguments[:n_positional]
        ctx.pushvalue(ctx.call_function(w_function, arguments, keywords))

    def eval(self, ctx):
        self.call(ctx, ())


class CallKw(Call):
    """CALL_KW of Python 3.13+: the tuple of keyword names is on top"""
    def eval(self, ctx):
        w_names = ctx.popvalue()
        self.call(ctx, w_names.value)


class CallEx(Instr):
    """CALL_FUNCTION_EX of Python 3, with the shape that the decoder found
    for its arguments (see decode_py3._fuse_star_call)"""
    def __init__(self, n_positional, n_keywords, has_kwslot):
        self.n_positional = n_positional
        self.n_keywords = n_keywords
        self.has_kwslot = has_kwslot

    def eval(self, ctx):
        keywords = {}
        if self.has_kwslot:
            if self.n_keywords is None:
                if ctx.popvalue() is not None:
                    raise FlowingError("Dict-unpacking is not RPython")
            else:
                items = ctx.popvalues(2 * self.n_keywords)
                for i in range(0, len(items), 2):
                    keywords[items[i].value] = items[i + 1]
        w_star = ctx.popvalue()
        arguments = ctx.popvalues(self.n_positional)
        w_function, arguments = pop_callable(ctx, arguments)
        ctx.pushvalue(ctx.call_function(w_function, arguments, keywords,
                                        w_star))


class MakeFunction(Instr):
    def __init__(self, ndefaults):
        self.ndefaults = ndefaults

    def eval(self, ctx):
        w_codeobj = ctx.popvalue()
        defaults = ctx.popvalues(self.ndefaults)
        ctx.pushvalue(ctx.newfunction(w_codeobj, defaults))


# the flags of MAKE_FUNCTION (3.12) and SET_FUNCTION_ATTRIBUTE (3.13+)
FUNCTION_DEFAULTS = 0x01
FUNCTION_KWDEFAULTS = 0x02
FUNCTION_ANNOTATIONS = 0x04
FUNCTION_CLOSURE = 0x08
FUNCTION_ANNOTATE = 0x10

def set_function_attribute(ctx, w_function, flag, w_value):
    """SET_FUNCTION_ATTRIBUTE of Python 3.13+, on the constant function
    that MAKE_FUNCTION made."""
    if flag == FUNCTION_DEFAULTS:
        if not isinstance(w_value, Constant):
            raise FlowingError("Dynamically created function must"
                               " have constant default values.")
        defaults_w = [const(value) for value in w_value.value]
        return ctx.newfunction(const(w_function.value.__code__), defaults_w)
    if flag in (FUNCTION_ANNOTATIONS, FUNCTION_ANNOTATE):
        return w_function
    if flag == FUNCTION_KWDEFAULTS:
        raise FlowingError("keyword-only arguments are not RPython")
    raise FlowingError("closures are not RPython")


class SetFunctionAttribute(Instr):
    def __init__(self, flag):
        self.flag = flag

    def eval(self, ctx):
        w_function = ctx.popvalue()
        w_value = ctx.popvalue()
        ctx.pushvalue(set_function_attribute(ctx, w_function, self.flag,
                                             w_value))


class MakeFunctionFlags(Instr):
    """MAKE_FUNCTION of 3.12: code object on top, below it the values of
    the flags"""
    def __init__(self, flags):
        self.flags = flags

    def eval(self, ctx):
        w_function = ctx.newfunction(ctx.popvalue(), [])
        for flag in (FUNCTION_CLOSURE, FUNCTION_ANNOTATIONS,
                     FUNCTION_KWDEFAULTS, FUNCTION_DEFAULTS):
            if self.flags & flag:
                w_function = set_function_attribute(ctx, w_function, flag,
                                                    ctx.popvalue())
        ctx.pushvalue(w_function)


# ____________________________________________________________
# Control flow

class Jump(JumpInstr):
    def eval(self, ctx):
        return self.target


class PopJumpIf(JumpInstr):
    """Pop the top item and jump if its truth value is 'cond'."""
    def __init__(self, cond, target):
        self.cond = cond
        self.target = target

    def eval(self, ctx):
        w_value = ctx.popvalue()
        if ctx.guessbool(op.bool(w_value).eval(ctx)) == self.cond:
            return self.target


class JumpIfOrPop(JumpInstr):
    """Jump, keeping the top item, if its truth value is 'cond'.
    Otherwise pop it."""
    def __init__(self, cond, target):
        self.cond = cond
        self.target = target

    def eval(self, ctx):
        w_value = ctx.peekvalue()
        if ctx.guessbool(op.bool(w_value).eval(ctx)) == self.cond:
            return self.target
        ctx.popvalue()


class PopJumpIfNone(JumpInstr):
    """Pop the top item and jump if whether it is None is 'is_none'."""
    def __init__(self, is_none, target):
        self.is_none = is_none
        self.target = target

    def eval(self, ctx):
        w_value = ctx.popvalue()
        if ctx.guessbool(op.is_(w_value, w_None).eval(ctx)) == self.is_none:
            return self.target


class GetIter(Instr):
    def eval(self, ctx):
        w_iterable = ctx.popvalue()
        ctx.pushvalue(op.iter(w_iterable).eval(ctx))


class ForIter(JumpInstr):
    """Push the next item of the iterator on top of the stack. When it
    is exhausted, pop the iterator and jump to 'target'."""
    def eval(self, ctx):
        w_iterator = ctx.peekvalue()
        ctx.blockstack.append(IterBlock(ctx, self.target))
        w_nextitem = op.next(w_iterator).eval(ctx)
        ctx.blockstack.pop()
        ctx.pushvalue(w_nextitem)


class ForIterToEndFor(JumpInstr):
    """FOR_ITER of Python 3.12+: the iterator is 'depth' items below the
    top, and stays on the stack when it is exhausted, for END_FOR to pop
    it with a placeholder above it."""
    def __init__(self, target, depth):
        self.target = target
        self.depth = depth

    def eval(self, ctx):
        w_iterator = ctx.peekvalue(self.depth)
        ctx.blockstack.append(IterToEndForBlock(ctx, self.target))
        w_nextitem = op.next(w_iterator).eval(ctx)
        ctx.blockstack.pop()
        ctx.pushvalue(w_nextitem)


class ReturnValue(Instr):
    def eval(self, ctx):
        raise Return(ctx.popvalue())


class YieldValue(Instr):
    def eval(self, ctx):
        assert ctx.code.is_generator
        w_result = ctx.popvalue()
        op.yield_(w_result).eval(ctx)
        # XXX yield expressions not supported. This will blow up if the value
        # isn't popped straightaway.
        ctx.pushvalue(None)


class Py2Raise(Instr):
    """Python 2 'raise' with 0 to 3 arguments (type, value, traceback)."""
    def __init__(self, nargs):
        self.nargs = nargs

    def eval(self, ctx):
        nargs = self.nargs
        if nargs == 0:
            if ctx.last_exception is not None:
                w_exc = ctx.last_exception
            else:
                w_exc = const(TypeError(
                    "raise: no active exception to re-raise"))
            raise Raise(w_exc)
        if nargs >= 3:
            ctx.popvalue()
        if nargs >= 2:
            w_value = ctx.popvalue()
            w_type = ctx.popvalue()
            operror = ctx.exc_from_raise(w_type, w_value)
        else:
            w_type = ctx.popvalue()
            operror = ctx.exc_from_raise(w_type, w_None)
        raise Raise(operror)


class Py3Raise(Py2Raise):
    """'raise' of Python 3: with two arguments, 'raise exc from cause'"""
    def eval(self, ctx):
        if self.nargs == 2:
            w_cause = ctx.popvalue()
            if w_cause != w_None:
                raise FlowingError("raise ... from is not RPython, "
                                   "except 'from None'")
            return Py2Raise(1).eval(ctx)
        return Py2Raise.eval(self, ctx)


# ____________________________________________________________
# Python 3.11+ exception table handlers
#
# Entering a handler pushes the Raise signal (see FlowContext.enter_handler)

class PushExcInfo(Instr):
    def eval(self, ctx):
        signal = ctx.popvalue()
        if ctx.last_exception is None:
            ctx.pushvalue(w_None)
        else:
            ctx.pushvalue(Raise(ctx.last_exception))
        ctx.pushvalue(signal)
        ctx.last_exception = signal.w_exc


class PopExcept(Instr):
    def eval(self, ctx):
        previous = ctx.popvalue()
        if isinstance(previous, Raise):
            ctx.last_exception = previous.w_exc
        else:
            ctx.last_exception = None


class CheckExcMatch(Instr):
    def eval(self, ctx):
        w_check_class = ctx.popvalue()
        signal = ctx.peekvalue()
        ctx.pushvalue(const(ctx.exception_match(signal.w_exc.w_type,
                                                w_check_class)))


class Reraise(Instr):
    def __init__(self, oparg):
        self.oparg = oparg

    def eval(self, ctx):
        raise ctx.popvalue()


class BeforeWith(Instr):
    """As SetupWith, but the exception table covers the block"""
    def eval(self, ctx):
        w_manager = ctx.popvalue()
        w_exit = op.getattr(w_manager, const("__exit__")).eval(ctx)
        ctx.pushvalue(w_exit)
        w_enter = op.getattr(w_manager, const('__enter__')).eval(ctx)
        ctx.pushvalue(op.simple_call(w_enter).eval(ctx))


class WithExceptStart(Instr):
    """Call __exit__, 'exit_depth' items below the exception"""
    def __init__(self, exit_depth):
        self.exit_depth = exit_depth

    def eval(self, ctx):
        # Note: RPython context managers receive None in lieu of tracebacks
        # and cannot suppress the exception.
        w_exc = ctx.peekvalue().w_exc
        w_exitfunc = ctx.peekvalue(self.exit_depth)
        # The annotator won't allow to merge exception types with None.
        # Replace it with the exception value...
        op.simple_call(w_exitfunc, w_exc.w_value, w_exc.w_value, w_None
                       ).eval(ctx)
        ctx.pushvalue(w_None)


# ____________________________________________________________
# Python 2 block stack

class SetupLoop(JumpInstr):
    def eval(self, ctx):
        ctx.blockstack.append(LoopBlock(ctx, self.target))


class SetupExcept(JumpInstr):
    def eval(self, ctx):
        ctx.blockstack.append(ExceptBlock(ctx, self.target))


class SetupFinally(JumpInstr):
    def eval(self, ctx):
        ctx.blockstack.append(FinallyBlock(ctx, self.target))


class SetupWith(JumpInstr):
    def eval(self, ctx):
        # A simpler version than the 'real' 2.7 one: directly call
        # manager.__enter__(), don't use special lookup functions which
        # don't make sense on the RPython type system.
        w_manager = ctx.peekvalue()
        w_exit = op.getattr(w_manager, const("__exit__")).eval(ctx)
        ctx.settopvalue(w_exit)
        w_enter = op.getattr(w_manager, const('__enter__')).eval(ctx)
        w_result = op.simple_call(w_enter).eval(ctx)
        ctx.blockstack.append(WithBlock(ctx, self.target))
        ctx.pushvalue(w_result)


class PopBlock(Instr):
    def eval(self, ctx):
        block = ctx.blockstack.pop()
        block.cleanupstack(ctx)


class BreakLoop(Instr):
    def eval(self, ctx):
        raise Break


class ContinueLoop(JumpInstr):
    def eval(self, ctx):
        raise Continue(self.target)


class EndFinally(Instr):
    def eval(self, ctx):
        # unlike CPython, there are two statically distinct cases: the
        # END_FINALLY might be closing an 'except' block or a 'finally'
        # block. In the first case, the stack contains three items:
        #   [exception type we are now handling]
        #   [exception value we are now handling]
        #   [Raise]
        # In the case of a finally: block, the stack contains only one
        # item (unlike CPython which can have 1, 2 or 3 items):
        #   [subclass of FlowSignal]
        w_top = ctx.popvalue()
        if w_top == w_None:
            # finally: block with no unroller active
            return
        elif isinstance(w_top, FlowSignal):
            # case of a finally: block
            raise w_top
        else:
            # case of an except: block. We popped the exception type
            ctx.popvalue()        #     Now we pop the exception value
            signal = ctx.popvalue()
            raise signal


class WithCleanup(Instr):
    def eval(self, ctx):
        # Note: RPython context managers receive None in lieu of tracebacks
        # and cannot suppress the exception.
        unroller = ctx.popvalue()
        w_exitfunc = ctx.popvalue()
        ctx.pushvalue(unroller)

        if isinstance(unroller, Raise):
            w_exc = unroller.w_exc
            # The annotator won't allow to merge exception types with None.
            # Replace it with the exception value...
            op.simple_call(w_exitfunc, w_exc.w_value, w_exc.w_value, w_None
                           ).eval(ctx)
        else:
            op.simple_call(w_exitfunc, w_None, w_None, w_None).eval(ctx)


# ____________________________________________________________
# Python 2 print statement

class PrintItem(Instr):
    def eval(self, ctx):
        w_item = ctx.popvalue()
        w_s = op.str(w_item).eval(ctx)
        ctx.appcall(rpython_print_item, w_s)


class PrintNewline(Instr):
    def eval(self, ctx):
        ctx.appcall(rpython_print_newline)
