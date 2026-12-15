"""RfcommPrinter mit nachgebildetem macOS-Bluetooth (IOBluetooth/Foundation) testen."""
import sys
import types

import pytest


class _Obj:
    @classmethod
    def alloc(cls):
        return cls()

    def init(self):
        return self


class _Channel:
    def getMTU(self):
        return 127

    def closeChannel(self):
        pass


class _Dev:
    def __init__(self, fails):
        self.fails = fails
        self.opens = 0
        self.closed = 0

    def name(self):
        return "PT-P710BT7381"

    def addressString(self):
        return "98-6e-e8-47-95-08"

    def isConnected(self):
        return True

    def openConnection(self):
        return 0

    def closeConnection(self):
        self.closed += 1
        return 0

    def openRFCOMMChannelSync_withChannelID_delegate_(self, _, cid, delegate):
        self.opens += 1
        if self.opens <= self.fails:
            return (-536870212, None)  # kIOReturnError wie beim Nutzer
        return (0, _Channel())

    def getServiceRecordForUUID_(self, uuid):
        return None

    def performSDPQuery_(self, _):
        return 0


@pytest.fixture
def fake_macos(monkeypatch):
    foundation = types.ModuleType("Foundation")
    foundation.NSObject = _Obj
    foundation.NSRunLoop = type("NSRunLoop", (), {"currentRunLoop": staticmethod(lambda: type("RL", (), {"runUntilDate_": lambda self, d: None})())})
    foundation.NSDate = type("NSDate", (), {"dateWithTimeIntervalSinceNow_": staticmethod(lambda s: s)})
    iob = types.ModuleType("IOBluetooth")
    iob.IOBluetoothSDPUUID = type("U", (), {"uuid16_": staticmethod(lambda x: x)})
    monkeypatch.setitem(sys.modules, "Foundation", foundation)
    monkeypatch.setitem(sys.modules, "IOBluetooth", iob)
    from ptouch_connector import transport
    monkeypatch.setattr(transport, "_DELEGATE_CLASS", None)
    return transport


def test_retry_after_refused_connection(fake_macos):
    dev = _Dev(fails=1)
    p = fake_macos.RfcommPrinter(device=dev, log=lambda m: None)
    assert p.channel is not None and dev.opens == 2 and dev.closed == 1


def test_clear_error_after_all_attempts(fake_macos):
    dev = _Dev(fails=99)
    with pytest.raises(OSError) as e:
        fake_macos.RfcommPrinter(device=dev, log=lambda m: None)
    assert "abgelehnt" in str(e.value) and "Brother-App" in str(e.value)
