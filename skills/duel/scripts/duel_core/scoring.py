from contextlib import ExitStack
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile


def _number(value):
    if type(value) not in (int, float, Decimal):
        raise ValueError("expected a finite number")
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("expected a nonnegative finite number")
    return Fraction(number)


def performance(measurements, weights, noise=0.05):
    """Score paired workload medians with one weighted average per label."""
    if not measurements or len(measurements) != len(weights):
        raise ValueError("each workload needs a weight and paired medians")
    noise = _number(noise)
    weights = [_number(weight) for weight in weights]
    if not all(weights):
        raise ValueError("workload weights must be positive")
    scores = {"A": Fraction(0), "B": Fraction(0)}
    for row, weight in zip(measurements, weights):
        if not isinstance(row, dict) or row.get("direction") not in ("latency", "throughput"):
            raise ValueError("unknown workload direction")
        if row.get("comparable", True) is not True:
            raise ValueError("incomparable measurements")
        if any(row.get(label) is None for label in scores):
            raise ValueError("repeat the measurement with a larger batch")
        values = {label: _number(row[label]) for label in scores}
        if not all(values.values()):
            raise ValueError("repeat the measurement with a larger batch")
        low, high = min(values.values()), max(values.values())
        latency = row["direction"] == "latency"
        best = low if latency else high
        for label, value in values.items():
            ratio = 1
            if high - low > noise * best:
                ratio = best / value if latency else value / best
            scores[label] += weight * ratio
    weight_sum = sum(weights)
    # The first fractional digit determines half-up rounding of a nonnegative score.
    result = {}
    for label, score in scores.items():
        tenths = 50 * score // weight_sum
        result[label] = int(Decimal(tenths).scaleb(-1).to_integral_value(rounding=ROUND_HALF_UP))
    return result


LIMITS = {"contract": 30, "correctness": 20, "design": 15, "tests": 15,
          "safety": 10, "simplicity": 5, "performance": 5}
LABELS = {"judge1": ("A", "B"), "judge2": ("X", "Y")}


def _labels(expected):
    if not isinstance(expected, dict) or set(expected) != {"judge", "packet_digest", "performance"}:
        raise ValueError("invalid panel expectations")
    judge = expected["judge"]
    digest = expected["packet_digest"]
    if not isinstance(judge, str) or judge not in LABELS:
        raise ValueError("unknown judge")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("invalid packet digest")
    labels = LABELS[judge]
    fixed = expected["performance"]
    if fixed is not None:
        if not isinstance(fixed, dict) or set(fixed) != set(labels):
            raise ValueError("invalid prescribed performance")
        if any(type(score) is not int or not 0 <= score <= 5 for score in fixed.values()):
            raise ValueError("invalid prescribed performance")
    return labels


def _evidence(item, text_fields):
    if not isinstance(item, dict) or set(item) != {"file", "line", *text_fields}:
        raise ValueError("evidence needs a packet file, line and explanation")
    if not all(isinstance(item[key], str) and item[key].strip() for key in text_fields):
        raise ValueError("empty evidence explanation")
    path = item["file"]
    if (not isinstance(path, str) or any(part in ("", ".", "..") for part in path.split("/"))
            or "\\" in path or any(ord(char) < 32 for char in path)):
        raise ValueError("evidence needs a packet-relative file")
    try:
        for key in ("file", *text_fields):
            item[key].encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("evidence must be valid Unicode text") from None
    if type(item["line"]) is not int or item["line"] < 1:
        raise ValueError("evidence needs a positive line number")


def _validate_vote(data, expected):
    labels = _labels(expected)
    if not isinstance(data, dict) or set(data) != set(labels):
        raise ValueError("vote must contain exactly the packet labels")
    required = LIMITS.keys() | {"blockers", "reasons"}
    for label, row in data.items():
        if not isinstance(row, dict) or row.keys() - {"total"} != required:
            raise ValueError("missing or unexpected score fields")
        for key, limit in LIMITS.items():
            if type(row[key]) is not int or not 0 <= row[key] <= limit:
                raise ValueError("criterion requires an integer in its allowed range")
        total = sum(row[key] for key in LIMITS)
        if "total" in row and (type(row["total"]) is not int or row["total"] != total):
            raise ValueError("incorrect total")
        fixed = expected["performance"]
        if fixed is not None and row["performance"] != fixed[label]:
            raise ValueError("performance must match the prescribed score")
        reductions = {key for key, limit in LIMITS.items() if row[key] < limit}
        if not isinstance(row["reasons"], dict) or set(row["reasons"]) != reductions:
            raise ValueError("each deduction needs its own cited reason")
        for item in row["reasons"].values():
            _evidence(item, ("detail",))
        if not isinstance(row["blockers"], list):
            raise ValueError("blockers must be a list")
        for item in row["blockers"]:
            _evidence(item, ("claim", "reproduce"))
        row["total"] = total
    return data


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _invalid_constant(_):
    raise ValueError("invalid JSON number")


def _parse(raw):
    if not isinstance(raw, bytes):
        raise ValueError("expected UTF-8 bytes")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys,
                          parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise ValueError("expected strict UTF-8 JSON with unique keys") from None


def _panel_directory(panel, create=False):
    path = Path(panel).absolute()
    if path.resolve() != path:
        raise ValueError("private panel path must be direct")
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if path.exists():
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("panel requires a controller-private directory")
    return path


def _expectations_digest(expected):
    return hashlib.sha256(json.dumps(expected, sort_keys=True).encode("utf-8")).hexdigest()


def seal_vote(panel, report, expected, *, resume=False):
    """Validate a judge's UTF-8 bytes and publish one exclusive private seal."""
    _validate_vote(_parse(report), expected)
    directory = _panel_directory(panel, create=True)
    record = {"expectations_sha256": _expectations_digest(expected), "report": report.decode("utf-8"),
              "sha256": hashlib.sha256(report).hexdigest()}
    encoded = json.dumps(record, sort_keys=True).encode("utf-8")
    target = directory / (expected["judge"] + ".seal")
    existing = resume and target.exists()
    if not existing:
        with NamedTemporaryFile(dir=directory) as staged:
            staged.write(encoded)
            staged.flush()
            os.fchmod(staged.fileno(), 0o400)
            os.fsync(staged.fileno())
            try:
                os.link(staged.name, target)
            except FileExistsError:
                if not resume:
                    raise ValueError("vote already sealed") from None
                existing = True
    if existing:
        with ExitStack() as stack:
            stream = _open_seal(stack, directory, expected["judge"])
            if stream.read() != encoded:
                raise ValueError("vote differs from pending submission")
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return {"status": "sealed"}


def _read_vote(stream, expected, digests):
    record = _parse(stream.read())
    if not isinstance(record, dict) or set(record) != {"expectations_sha256", "report", "sha256"}:
        raise ValueError("invalid seal")
    if _expectations_digest(expected) != record["expectations_sha256"] or not isinstance(record["report"], str):
        raise ValueError("seal does not match the panel")
    raw = record["report"].encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != record["sha256"] or digests is not None and digest != digests.get(expected["judge"]):
        raise ValueError("seal checksum mismatch")
    return _validate_vote(_parse(raw), expected)


def _open_seal(stack, directory, judge):
    fd = os.open(directory / (judge + ".seal"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o400):
        raise ValueError("invalid private seal")
    return stack.enter_context(open(fd, "rb", closefd=False))


def load_sealed_votes(panel, expectations, *, digests=None):
    """Open both votes together for controller adjudication."""
    directory = _panel_directory(panel)
    if not isinstance(expectations, (list, tuple)) or len(expectations) != 2:
        raise ValueError("panel incomplete")
    for expected in expectations:
        _labels(expected)
    if {e["judge"] for e in expectations} != set(LABELS):
        raise ValueError("panel incomplete")
    with ExitStack() as stack:
        try:
            streams = {judge: _open_seal(stack, directory, judge) for judge in LABELS}
        except FileNotFoundError:
            raise ValueError("panel incomplete") from None
        except OSError:
            raise ValueError("cannot open private seal") from None
        return {e["judge"]: _read_vote(streams[e["judge"]], e, digests) for e in expectations}
