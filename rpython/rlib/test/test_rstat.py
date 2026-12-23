import stat

from rpython.rtyper.test.test_llinterp import interpret


MODES = [0o040755, 0o100644, 0o120777, 0o020600, 0o060660, 0o010644,
         0o140755]

def test_the_stat_mode_tests_translate_and_agree_with_the_host():
    def f(mode):
        return (stat.S_ISDIR(mode) + 2 * stat.S_ISCHR(mode) +
                4 * stat.S_ISBLK(mode) + 8 * stat.S_ISREG(mode) +
                16 * stat.S_ISFIFO(mode) + 32 * stat.S_ISLNK(mode) +
                64 * stat.S_ISSOCK(mode) + 128 * stat.S_IFMT(mode) +
                stat.S_IMODE(mode))
    for mode in MODES:
        assert interpret(f, [mode]) == f(mode)
