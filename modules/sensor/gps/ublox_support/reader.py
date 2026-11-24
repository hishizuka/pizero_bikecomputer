"""Validate UBX frames while avoiding unused satellite and navigation fields."""

from dataclasses import dataclass
from math import sqrt
from statistics import median
from struct import Struct
from typing import ClassVar

from pyubx2 import GET, UBX_PROTOCOL, VALCKSUM, UBXParseError, UBXReader
from pyubx2.ubxhelpers import calc_checksum

G_NAV_SAT_HEADER = b"\xb5\x62\x01\x35"
G_RXM_SFRBX_HEADER = b"\xb5\x62\x02\x13"
G_PARSE_FULL = 1  # Also matches the boolean mode in older pyubx2.
_NAV_SAT_RECORD = Struct("<BBbbhhI")


@dataclass(frozen=True, slots=True)
class NavSatSummary:
    num_svs: int
    used_svs: int
    itow_ms: int = 0
    cno_mean_used: float | None = None
    cno_median_used: float | None = None
    cno_over25_used: int = 0
    cno_max: int | None = None
    pr_res_rms_used: float | None = None
    used_low_elev: int = 0
    identity: ClassVar[str] = "NAV-SAT"


@dataclass(frozen=True, slots=True)
class SfrbxHeader:
    gnssId: int
    svId: int
    sigId: int
    numWords: int
    identity: ClassVar[str] = "RXM-SFRBX"


def parse_sfrbx_header(message, validate=VALCKSUM):
    if len(message) < 16 or message[:4] != G_RXM_SFRBX_HEADER:
        raise UBXParseError("Incomplete RXM-SFRBX frame")
    payload_size = int.from_bytes(message[4:6], "little")
    if len(message) != payload_size + 8 or payload_size != 8 + 4 * message[10]:
        raise UBXParseError("RXM-SFRBX length or word count mismatch")
    if validate & VALCKSUM and calc_checksum(message[2:-2]) != message[-2:]:
        raise UBXParseError("RXM-SFRBX checksum mismatch")
    return SfrbxHeader(message[6], message[7], message[8], message[10])


def parse_nav_sat(message, validate=VALCKSUM):
    if len(message) < 16 or message[:4] != G_NAV_SAT_HEADER:
        raise UBXParseError("Incomplete NAV-SAT frame")
    payload_size = int.from_bytes(message[4:6], "little")
    if len(message) != payload_size + 8 or payload_size != 8 + 12 * message[11]:
        raise UBXParseError("NAV-SAT length or satellite count mismatch")
    if message[10] != 1:
        raise UBXParseError(f"Unsupported NAV-SAT version {message[10]}")
    if validate & VALCKSUM and calc_checksum(message[2:-2]) != message[-2:]:
        raise UBXParseError("NAV-SAT checksum mismatch")
    num_svs = message[11]
    cno_max = 0
    used_cno = []
    residual_sum_sq = 0
    used_low_elev = 0
    for _, _, cno, elev, _azim, pr_res, flags in _NAV_SAT_RECORD.iter_unpack(
        memoryview(message)[14:-2]
    ):
        cno_max = max(cno_max, cno)
        # svUsed is bit 3. The other flags do not filter the used subset.
        if flags & (1 << 3):
            used_cno.append(cno)
            residual_sum_sq += pr_res * pr_res
            used_low_elev += -90 <= elev < 15
    used_svs = len(used_cno)
    return NavSatSummary(
        num_svs=num_svs,
        used_svs=used_svs,
        itow_ms=int.from_bytes(message[6:10], "little"),
        cno_mean_used=sum(used_cno) / used_svs if used_svs else None,
        cno_median_used=median(used_cno) if used_svs else None,
        cno_over25_used=sum(cno > 25 for cno in used_cno),
        cno_max=cno_max if num_svs else None,
        pr_res_rms_used=sqrt(residual_sum_sq / used_svs) / 10 if used_svs else None,
        used_low_elev=used_low_elev,
    )


class UBloxReader(UBXReader):
    def _parse_ubx(self, hdr):
        # Recent pyubx2 versions call UBXReader.parse directly.
        if self._parsing != G_PARSE_FULL:
            return super()._parse_ubx(hdr)

        header = self._read_bytes(4)
        payload_size = int.from_bytes(header[2:], "little")
        raw = hdr + header + self._read_bytes(payload_size + 2)
        if not self._protfilter & UBX_PROTOCOL:
            return raw, None
        # The message filter was added after pyubx2 1.3.1.
        if getattr(self, "_filtermsg", False):
            message_id = int.from_bytes(header[:2], "big")
            if message_id not in self._msgfilter:
                return raw, None
        return raw, self.parse(
            raw,
            msgmode=self._msgmode,
            validate=self._validate,
            parsebitfield=self._parsebf,
        )

    @staticmethod
    def parse(message, msgmode=GET, validate=VALCKSUM, parsebitfield=1):
        if msgmode == GET and message[:4] == G_NAV_SAT_HEADER:
            return parse_nav_sat(message, validate)
        if (
            msgmode == GET
            and message[:4] == G_RXM_SFRBX_HEADER
            and len(message) >= 16
            and message[12] == 2
            and (message[6], message[8]) != (5, 1)
        ):
            # Preserve full QZSS L1S parsing and the existing handling of other versions.
            return parse_sfrbx_header(message, validate)
        return UBXReader.parse(
            message, msgmode=msgmode, validate=validate, parsebitfield=parsebitfield
        )
