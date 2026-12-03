"""pglz: PostgreSQL's own LZ compressor, src/common/pg_lzcompress.c.

The output is a series of control bytes, each followed by up to eight
items: a literal byte (control bit 0) or a back-reference tag (control
bit 1) of two or three bytes: 4 bits of length - 3 and 12 bits of offset,
and a third byte for lengths of 18 to 273. Matches are found through hash
chains over the last 4096 input positions.

This is a line-by-line port, so that its output is byte-identical to the
server's, history table, hash and give-up rules included. One platform
detail: the hash reads `char`, which is signed on the platform the course
was recorded on (macOS on ARM, as on x86), so bytes >= 0x80 hash as
negative numbers; where char is unsigned (Linux on ARM) they hash
differently. Matches are always checked byte by byte, so the hash only
decides which earlier positions are tried, and in what order. tinypg
follows the signed version; the recorded tests, which include bytes above
0x7F, come out the same either way.
"""

from typing import NamedTuple

PGLZ_MAX_HISTORY_LISTS = 8192   # largest hash table
PGLZ_HISTORY_SIZE = 4096        # positions remembered
PGLZ_MAX_MATCH = 273
INT_MAX = 2**31 - 1


class Strategy(NamedTuple):
    min_input_size: int    # shorter input is not compressed
    max_input_size: int
    min_comp_rate: int     # percent the output must save
    first_success_by: int  # give up if no match within this many output bytes
    match_size_good: int   # stop following a hash chain at a match this long
    match_size_drop: int   # ... lowering that by this percent per entry


PGLZ_STRATEGY_DEFAULT = Strategy(32, INT_MAX, 25, 1024, 128, 10)


def _schar(b):
    return b - 256 if b >= 128 else b


def _hist_idx(s, i, end, mask):
    """pglz_hist_idx(): hash of the next 4 bytes (fewer at the very end)."""
    if end - i < 4:
        return _schar(s[i]) & mask
    return ((_schar(s[i]) << 6) ^ (_schar(s[i + 1]) << 4)
            ^ (_schar(s[i + 2]) << 2) ^ _schar(s[i + 3])) & mask


def compress(source, strategy=PGLZ_STRATEGY_DEFAULT):
    """pglz_compress(): the compressed bytes, or None if it does not pay."""
    slen = len(source)
    if (strategy.match_size_good <= 0 or slen < strategy.min_input_size
            or slen > strategy.max_input_size):
        return None
    good_match = min(max(strategy.match_size_good, 17), PGLZ_MAX_MATCH)
    good_drop = min(max(strategy.match_size_drop, 0), 100)
    need_rate = min(max(strategy.min_comp_rate, 0), 99)
    if slen > INT_MAX // 100:
        result_max = (slen // 100) * (100 - need_rate)
    else:
        result_max = (slen * (100 - need_rate)) // 100
    hashsz = (512 if slen < 128 else 1024 if slen < 256 else 2048 if slen < 512
              else 4096 if slen < 1024 else 8192)
    mask = hashsz - 1

    # The history: hist_start[hash] is the newest entry with that hash; each
    # entry links to older ones (nxt) and newer ones (prev). Entry 0 means
    # "none"; entries 1..4096 are reused round-robin once all are taken.
    hist_start = [0] * hashsz
    nxt = [0] * (PGLZ_HISTORY_SIZE + 1)
    prev = [None] * (PGLZ_HISTORY_SIZE + 1)
    hindex = [0] * (PGLZ_HISTORY_SIZE + 1)
    pos = [0] * (PGLZ_HISTORY_SIZE + 1)
    hist_next, recycle = 1, False

    def hist_add(i):
        """pglz_hist_add(): remember that position i starts its 4 bytes."""
        nonlocal hist_next, recycle
        h = _hist_idx(source, i, slen, mask)
        e = hist_next
        if recycle:                        # unlink the entry being reused
            if prev[e] is None:
                hist_start[hindex[e]] = nxt[e]
            else:
                nxt[prev[e]] = nxt[e]
            prev[nxt[e]] = prev[e]
        nxt[e] = hist_start[h]
        prev[e] = None
        hindex[e] = h
        pos[e] = i
        prev[hist_start[h]] = e            # entry 0 gets scribbled on, harmlessly
        hist_start[h] = e
        hist_next += 1
        if hist_next >= PGLZ_HISTORY_SIZE + 1:
            hist_next, recycle = 1, True

    def find_match(i):
        """pglz_find_match(): the longest earlier match, (length, offset)."""
        good = good_match
        length = off = 0
        e = hist_start[_hist_idx(source, i, slen, mask)]
        while e != 0:
            ip, hp = i, pos[e]
            thisoff = ip - hp
            if thisoff >= 0x0FFF:
                break
            thislen = 0
            if length >= 16:
                if source[ip:ip + length] == source[hp:hp + length]:
                    thislen, ip, hp = length, ip + length, hp + length
                    while ip < slen and source[ip] == source[hp] and thislen < PGLZ_MAX_MATCH:
                        thislen, ip, hp = thislen + 1, ip + 1, hp + 1
            else:
                while ip < slen and source[ip] == source[hp] and thislen < PGLZ_MAX_MATCH:
                    thislen, ip, hp = thislen + 1, ip + 1, hp + 1
            if thislen > length:
                length, off = thislen, thisoff
            e = nxt[e]
            if e != 0:
                if length >= good:
                    break
                good -= (good * good_drop) // 100
        return (length, off) if length > 2 else None

    out = bytearray()
    ctrlp, ctrlb, ctrl = -1, 0, 0          # -1: the dummy control byte

    def out_ctrl():
        nonlocal ctrlp, ctrlb, ctrl
        if (ctrl & 0xFF) == 0:             # 8 items done: start a control byte
            if ctrlp >= 0:
                out[ctrlp] = ctrlb
            ctrlp = len(out)
            out.append(0)
            ctrlb, ctrl = 0, 1

    found_match = False
    dp = 0
    while dp < slen:
        if len(out) >= result_max:
            return None
        if not found_match and len(out) >= strategy.first_success_by:
            return None
        m = find_match(dp)
        if m:
            length, off = m
            out_ctrl()                     # pglz_out_tag()
            ctrlb |= ctrl
            ctrl = (ctrl << 1) & 0xFF
            if length > 17:
                out += bytes([((off & 0xF00) >> 4) | 0x0F, off & 0xFF, length - 18])
            else:
                out += bytes([((off & 0xF00) >> 4) | (length - 3), off & 0xFF])
            for _ in range(length):
                hist_add(dp)
                dp += 1
            found_match = True
        else:
            out_ctrl()                     # pglz_out_literal()
            out.append(source[dp])
            ctrl = (ctrl << 1) & 0xFF
            hist_add(dp)
            dp += 1
    if ctrlp >= 0:
        out[ctrlp] = ctrlb
    if len(out) >= result_max:
        return None
    return bytes(out)


def decompress(source, rawsize):
    """pglz_decompress(): rawsize bytes back from the compressed form."""
    out = bytearray()
    sp = 0
    while sp < len(source) and len(out) < rawsize:
        ctrl = source[sp]
        sp += 1
        for _ in range(8):
            if sp >= len(source) or len(out) >= rawsize:
                break
            if ctrl & 1:                   # a tag: length and offset
                length = (source[sp] & 0x0F) + 3
                off = ((source[sp] & 0xF0) << 4) | source[sp + 1]
                sp += 2
                if length == 18:
                    length += source[sp]
                    sp += 1
                if off == 0 or off > len(out):
                    raise ValueError("compressed pglz data is corrupt")
                length = min(length, rawsize - len(out))
                for _ in range(length):    # may overlap: copy byte by byte
                    out.append(out[-off])
            else:
                out.append(source[sp])
                sp += 1
            ctrl >>= 1
    if len(out) != rawsize:
        raise ValueError("compressed pglz data is corrupt")
    return bytes(out)
