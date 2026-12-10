"""
The decoder for the bytecode of the host Python.
"""
import sys

if sys.version_info[0] >= 3:
    from rpython.flowspace.decode_py3 import Py3Decoder as HostDecoder
else:
    from rpython.flowspace.decode_py27 import Py2Decoder as HostDecoder


def decode_code(code):
    """Decode a host code object into a FlowCode."""
    return HostDecoder(code).decode()
