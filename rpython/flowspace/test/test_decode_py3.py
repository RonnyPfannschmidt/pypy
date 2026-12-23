import opcode

from rpython.flowspace import instr as I
from rpython.flowspace.decode_py3 import Py3Decoder


def read(func):
    return list(Py3Decoder(func.__code__).read())

def decode(func):
    return Py3Decoder(func.__code__).decode()


def loop(xs):
    total = 0
    for x in xs:
        if x:
            continue
        total += 1
    return total


def test_read_ends_at_return():
    assert read(loop)[-1][1] in ('RETURN_VALUE', 'RETURN_CONST')


def test_read_folds_extended_arg_into_the_argument():
    source = "def f():\n" + "".join(
        "    x = %d.5\n" % i for i in range(300)) + "    return x\n"
    namespace = {}
    exec(source, namespace)
    instrs = read(namespace['f'])
    assert max(oparg for _, opname, oparg in instrs
               if opname == 'LOAD_CONST') > 255


def test_linetable():
    decoder = Py3Decoder(loop.__code__)
    last_offset = decoder.read()[-1][0]
    assert decoder.linetable().offset2lineno(last_offset) == (
        loop.__code__.co_firstlineno + 6)


def test_jump_targets_are_positions():
    code = decode(loop)
    assert isinstance(code.instrs[-1], I.ReturnValue)
    jumps = [instr for instr in code.instrs
             if isinstance(instr, I.JumpInstr)]
    assert jumps
    for instr in jumps:
        assert 0 <= instr.target < len(code.instrs), instr


def test_exception_table_targets_are_positions():
    def f(x):
        try:
            x()
        except ValueError:
            return 1
        return 0
    code = decode(f)
    entries = code.exceptiontable.entries
    assert entries
    for start, end, target, depth, lasti, catches in entries:
        assert 0 <= target < len(code.instrs)
    [catching] = [entry for entry in entries if entry[5]]
    assert isinstance(code.instrs[catching[2]], I.PushExcInfo)


def test_cleanup_handlers_do_not_catch():
    def f(xs):
        return [x + 1 for x in xs]
    code = decode(f)
    assert not any(entry[5] for entry in code.exceptiontable.entries)


# opcodes that no code object contains: dis hides CACHE entries and
# instrumented or specialized forms, and pseudo-opcodes (numbered from 256)
# exist only in the compiler
NOT_IN_CODE_OBJECTS = set(['CACHE', 'RESERVED', 'ENTER_EXECUTOR',
                           'INTERPRETER_EXIT', 'EXIT_INIT_CHECK',
                           'TRACE_RECORD'])

# decoded away in Py3Decoder.read()
HANDLED_IN_READ = set(['EXTENDED_ARG', 'KW_NAMES'])

def test_every_opcode_is_decoded():
    opnames = set(name for name, num in opcode.opmap.items()
                  if num < 256 and not name.startswith('INSTRUMENTED_'))
    missing = (opnames - set(Py3Decoder.opcodes) - HANDLED_IN_READ -
               NOT_IN_CODE_OBJECTS)
    assert not missing
