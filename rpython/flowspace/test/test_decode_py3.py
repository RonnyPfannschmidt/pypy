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
