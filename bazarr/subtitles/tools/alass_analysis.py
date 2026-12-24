# coding=utf-8
"""Measure ALASS synchronization results and guard against warped or collapsed output.

alass-cli exits 0 even when a bad alignment collapses opening cues to 00:00:00,000
or applies a large shift/scale warp. Comparing the untouched input subtitle against
ALASS's output gives the actual shift, framerate scale factor, and cue integrity
without importing numpy (ALASS is the fallback engine on CPUs that lack AVX).
"""

import difflib
import math
import os
import re
import statistics

from charset_normalizer import detect as detect_charset
import pysubs2

_RATIO_RE = re.compile(
    r"ratio\s+is\s+([0-9]+(?:\.[0-9]+)?)(?:\s*/\s*([0-9]+(?:\.[0-9]+)?))?",
    re.IGNORECASE,
)
_BLOCK_SHIFT_RE = re.compile(
    r"shifted\s+block\s+of\s+(\d+)\s+subtitles?\b.*?\bby\s+"
    r"([+-]?)(\d+):(\d{2}):(\d{2})(?:\.(\d{1,3}))?",
    re.IGNORECASE,
)

_CLAMP_OUT_MAX_MS = 50
_CLAMP_IN_ANY_MIN_MS = 1000
_CLAMP_IN_NEAR_ZERO_MS = 5000
_CLAMP_IN_FAR_MS = 30000
_INVERSION_TOLERANCE_MS = 1000
_MIN_SCALE_FIT_SPAN_SECONDS = 10.0
_MIN_DISTORTION_SPAN_SECONDS = 60.0
_PLAUSIBLE_FPS_SCALE_MIN = 0.90
_PLAUSIBLE_FPS_SCALE_MAX = 1.12
_EXTREME_SCALE_MIN = 0.75
_EXTREME_SCALE_MAX = 1.35
_SAMPLE_BYTES = 65536


def _clean_seconds(value):
    rounded = round(float(value), 3)
    return 0.0 if abs(rounded) < 0.0005 else rounded


def _percentile(sorted_values, fraction):
    if not sorted_values:
        return None
    count = len(sorted_values)
    index = min(count - 1, max(0, int(math.ceil(fraction * count)) - 1))
    return sorted_values[index]


def _iqr(values):
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) < 4:
        return ordered[-1] - ordered[0]
    q25 = _percentile(ordered, 0.25)
    q75 = _percentile(ordered, 0.75)
    if q25 is None or q75 is None:
        return 0.0
    return q75 - q25


def _weighted_quantile(weighted_values, fraction):
    items = [(float(val), int(weight)) for val, weight in weighted_values if weight > 0]
    if not items:
        return None
    items.sort(key=lambda item: item[0])
    total_weight = sum(weight for _, weight in items)
    target = fraction * total_weight
    cumulative = 0
    for value, weight in items:
        cumulative += weight
        if cumulative >= target:
            return value
    return items[-1][0]


def parse_alass_stdout(stdout, stderr=""):
    """Extract FPS ratio, shifted blocks, and negative-timing warnings from ALASS output."""
    combined = "\n".join(part for part in (stdout, stderr) if part)
    reported_scale = None
    block_shifts = []
    reported_negative_timings = (
        "some subtitles now have negative timings" in combined.lower()
    )

    for match in _RATIO_RE.finditer(combined):
        try:
            numerator = float(match.group(1))
            denominator = float(match.group(2)) if match.group(2) else 1.0
            if numerator > 0 and denominator > 0:
                reported_scale = numerator / denominator
        except (TypeError, ValueError):
            continue

    for match in _BLOCK_SHIFT_RE.finditer(combined):
        try:
            count = int(match.group(1))
            sign = -1.0 if match.group(2) == "-" else 1.0
            hours = int(match.group(3))
            minutes = int(match.group(4))
            seconds = int(match.group(5))
            millis = int((match.group(6) or "0").ljust(3, "0"))
            shift_seconds = sign * (
                hours * 3600 + minutes * 60 + seconds + millis / 1000.0
            )
            if count > 0:
                block_shifts.append((count, shift_seconds))
        except (TypeError, ValueError):
            continue

    return {
        "reported_scale": reported_scale,
        "block_shifts": block_shifts,
        "reported_negative_timings": reported_negative_timings,
    }


def _decode_subtitle_bytes(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            yield raw.decode("utf-16")
        except UnicodeDecodeError:
            pass

    for utf8_candidate in ("utf-8-sig", "utf-8"):
        try:
            yield raw.decode(utf8_candidate, errors="strict")
            return
        except UnicodeDecodeError:
            continue

    detected = detect_charset(raw[:_SAMPLE_BYTES])
    detected_encoding = detected.get("encoding") if isinstance(detected, dict) else None
    seen = {"utf-8-sig", "utf-8"}
    for candidate in (detected_encoding, "cp1250", "cp1252", "latin-1"):
        if not candidate:
            continue
        key = candidate.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            yield raw.decode(candidate, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue


def _load_subtitle_cues(path):
    """Parse timed non-comment cues as (start_ms, end_ms, normalized_text), or None."""
    if not path or not os.path.isfile(str(path)):
        return None
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    if not raw or not raw.strip():
        return None

    subs = None
    for text in _decode_subtitle_bytes(raw):
        try:
            parsed = pysubs2.SSAFile.from_string(text)
        except Exception:
            continue
        if parsed is not None:
            subs = parsed
            break

    if subs is None:
        return None

    cues = []
    for event in subs:
        if getattr(event, "is_comment", False):
            continue
        normalized_text = " ".join((event.plaintext or "").split()).casefold()
        cues.append((int(event.start), int(event.end), normalized_text))
    return cues


def _pair_cues(in_cues, out_cues):
    if len(in_cues) == len(out_cues):
        return list(zip(in_cues, out_cues))

    in_texts = [cue[2] for cue in in_cues]
    out_texts = [cue[2] for cue in out_cues]
    matcher = difflib.SequenceMatcher(None, in_texts, out_texts, autojunk=False)
    pairs = []
    for block in matcher.get_matching_blocks():
        pairs.extend(
            (in_cues[block.a + offset], out_cues[block.b + offset])
            for offset in range(block.size)
        )
    return pairs


def _theil_sen_slope(points):
    """Estimate robust linear slope y / x from (x, y) pairs sorted by x."""
    if len(points) < 2:
        return None
    total_span = points[-1][0] - points[0][0]
    if total_span < _MIN_SCALE_FIT_SPAN_SECONDS:
        return None

    if len(points) > 80:
        step = (len(points) - 1) / 79.0
        sample = [points[round(i * step)] for i in range(80)]
    else:
        sample = points

    min_dx = max(5.0, 0.2 * total_span)
    slopes = []
    for i in range(len(sample)):
        x_i, y_i = sample[i]
        for j in range(i + 1, len(sample)):
            dx = sample[j][0] - x_i
            if dx >= min_dx:
                slopes.append((sample[j][1] - y_i) / dx)

    if not slopes:
        for i in range(len(sample)):
            x_i, y_i = sample[i]
            for j in range(i + 1, len(sample)):
                dx = sample[j][0] - x_i
                if dx >= 1.0:
                    slopes.append((sample[j][1] - y_i) / dx)

    return statistics.median(slopes) if slopes else None


def _select_measured_fps_scale(unclamped_points, measured_scale):
    """Accept a fitted slope as framerate scaling only when it explains the shifts linearly."""
    if measured_scale is None or abs(measured_scale - 1.0) <= 0.005:
        return 1.0
    if not (_PLAUSIBLE_FPS_SCALE_MIN <= measured_scale <= _PLAUSIBLE_FPS_SCALE_MAX):
        return 1.0

    raw_shifts = [y - x for x, y in unclamped_points]
    intercept = statistics.median(y - measured_scale * x for x, y in unclamped_points)
    residuals = [y - (measured_scale * x + intercept) for x, y in unclamped_points]
    resid_p90 = _percentile(sorted(abs(r) for r in residuals), 0.90)
    raw_iqr = _iqr(raw_shifts)
    resid_iqr = _iqr(residuals)

    if resid_p90 is not None and resid_p90 <= 15.0 and raw_iqr > 1.0:
        if resid_iqr <= 0.25 * raw_iqr:
            return measured_scale
    return 1.0


def _stdout_fallback_metrics(parsed_stdout, no_fix_framerate):
    block_shifts = parsed_stdout["block_shifts"]
    reported_scale = parsed_stdout["reported_scale"]
    if not block_shifts and reported_scale is None:
        return {}

    metrics = {}
    if no_fix_framerate:
        metrics["framerate_scale_factor"] = 1.0
    elif reported_scale is not None:
        metrics["framerate_scale_factor"] = round(reported_scale, 6)
    else:
        metrics["framerate_scale_factor"] = 1.0

    if block_shifts:
        weighted_shifts = [(shift, count) for count, shift in block_shifts]
        weighted_abs = [(abs(shift), count) for count, shift in block_shifts]
        median_shift = _weighted_quantile(weighted_shifts, 0.50)
        p90_abs_shift = _weighted_quantile(weighted_abs, 0.90)
        if median_shift is not None:
            metrics["offset_seconds"] = _clean_seconds(median_shift)
        if p90_abs_shift is not None:
            metrics["p90_offset_seconds"] = _clean_seconds(p90_abs_shift)
        if len(block_shifts) > 1:
            metrics["alass_split_blocks"] = len(block_shifts)

    return metrics


def _format_shift_summary(offset_seconds, scale):
    parts = []
    if offset_seconds is not None:
        parts.append(f"offset {offset_seconds:+.1f}s")
    if scale is not None:
        parts.append(f"scale {scale:.2f}")
    return f" ({', '.join(parts)})" if parts else ""


def analyze_alass_output(
    input_path,
    output_path,
    *,
    stdout="",
    stderr="",
    no_fix_framerate=False,
):
    """Measure ALASS's actual shift/scale and detect collapsed or corrupted output.

    Returns a dictionary of metrics to merge into ALASS's raw_result. When the
    input is not a parsable text subtitle (for example a binary .idx file or a
    synthetic unit-test placeholder), falls back to stdout parsing without
    falsely rejecting the run.
    """
    parsed_stdout = parse_alass_stdout(stdout, stderr)
    in_cues = _load_subtitle_cues(input_path)
    if not in_cues:
        return _stdout_fallback_metrics(parsed_stdout, no_fix_framerate)

    out_cues = _load_subtitle_cues(output_path)
    if not out_cues:
        return {
            "output_rejected_reason": (
                "alass produced an unreadable or empty subtitle file."
            ),
        }

    if len(in_cues) >= 5 and len(out_cues) < len(in_cues) * 0.5:
        return {
            "output_rejected_reason": (
                f"alass dropped too many subtitle cues "
                f"({len(out_cues)} of {len(in_cues)} remaining)."
            ),
        }

    pairs = _pair_cues(in_cues, out_cues)
    if not pairs:
        return {
            "output_rejected_reason": (
                "alass output cues no longer match the input subtitle."
            ),
        }

    clamped_any = 0
    clamped_not_near_zero = 0
    clamped_far = 0
    negative_starts = 0
    inverted_durations = 0
    unclamped_points = []
    all_points = []

    for (in_start, in_end, _), (out_start, out_end, _) in pairs:
        in_sec = in_start / 1000.0
        out_sec = out_start / 1000.0
        all_points.append((in_sec, out_sec))

        if out_start < 0:
            negative_starts += 1
        if in_end >= in_start and out_end < out_start:
            inverted_durations += 1

        is_newly_clamped = (
            0 <= out_start <= _CLAMP_OUT_MAX_MS and in_start > _CLAMP_OUT_MAX_MS
        )
        if is_newly_clamped:
            if in_start > _CLAMP_IN_ANY_MIN_MS:
                clamped_any += 1
            if in_start > _CLAMP_IN_NEAR_ZERO_MS:
                clamped_not_near_zero += 1
            if in_start >= _CLAMP_IN_FAR_MS:
                clamped_far += 1
        else:
            unclamped_points.append((in_sec, out_sec))

    fit_points = sorted(unclamped_points or all_points, key=lambda item: item[0])
    measured_scale = _theil_sen_slope(fit_points)
    reported_scale = parsed_stdout["reported_scale"]

    if no_fix_framerate:
        effective_scale = 1.0
    elif (
        reported_scale is not None
        and _EXTREME_SCALE_MIN <= reported_scale <= _EXTREME_SCALE_MAX
    ):
        if measured_scale is None or abs(measured_scale - reported_scale) <= 0.02:
            effective_scale = reported_scale
        else:
            effective_scale = _select_measured_fps_scale(fit_points, measured_scale)
    else:
        effective_scale = _select_measured_fps_scale(fit_points, measured_scale)

    residual_source = unclamped_points or all_points
    residuals = [
        out_sec - effective_scale * in_sec for in_sec, out_sec in residual_source
    ]
    abs_residuals = sorted(abs(val) for val in residuals)

    offset_seconds = _clean_seconds(statistics.median(residuals))
    p90_offset_seconds = _clean_seconds(_percentile(abs_residuals, 0.90))
    scale_for_report = round(effective_scale, 6)

    # Check output integrity before returning metrics.
    rejected_reason = None
    collapsed_count = max(clamped_not_near_zero, clamped_far, clamped_any)
    if (
        clamped_not_near_zero >= 3
        or clamped_far >= 2
        or (clamped_any >= 2 and clamped_any >= len(pairs) * 0.25)
    ):
        display_scale = (
            measured_scale
            if measured_scale is not None and abs(measured_scale - 1.0) > 0.005
            else scale_for_report
        )
        summary = _format_shift_summary(offset_seconds, display_scale)
        rejected_reason = (
            f"alass collapsed {collapsed_count} subtitle cues to 00:00:00,000{summary}."
        )
    elif negative_starts >= 2 or (
        inverted_durations >= 3 and inverted_durations >= len(pairs) * 0.1
    ):
        rejected_reason = "alass produced invalid negative or inverted cue timestamps."
    else:
        in_distinct = len({in_cue[0] // 100 for in_cue, _ in pairs})
        out_distinct = len({out_cue[0] // 100 for _, out_cue in pairs})
        if in_distinct >= 10 and out_distinct < in_distinct * 0.5:
            rejected_reason = (
                f"alass collapsed subtitle timestamps "
                f"({out_distinct} of {in_distinct} distinct cues remaining)."
            )

    if rejected_reason is None:
        ordered_in_pairs = 0
        inversions = 0
        for idx in range(len(pairs) - 1):
            in_curr, out_curr = pairs[idx]
            in_next, out_next = pairs[idx + 1]
            if in_next[0] >= in_curr[0]:
                ordered_in_pairs += 1
                if out_next[0] < out_curr[0] - _INVERSION_TOLERANCE_MS:
                    inversions += 1
        if (
            ordered_in_pairs >= 5
            and inversions >= 5
            and inversions >= ordered_in_pairs * 0.1
        ):
            rejected_reason = (
                f"alass corrupted subtitle cue ordering "
                f"({inversions} backward timestamp jumps)."
            )

    if rejected_reason is None and measured_scale is not None:
        fit_span = fit_points[-1][0] - fit_points[0][0]
        if (
            len(fit_points) >= 10
            and fit_span >= _MIN_DISTORTION_SPAN_SECONDS
            and (
                measured_scale < _EXTREME_SCALE_MIN
                or measured_scale > _EXTREME_SCALE_MAX
            )
        ):
            rejected_reason = (
                f"alass distorted subtitle timing scale to {measured_scale:.2f}."
            )

    metrics = {
        "offset_seconds": offset_seconds,
        "framerate_scale_factor": scale_for_report,
        "p90_offset_seconds": p90_offset_seconds,
        "clamped_to_zero_count": clamped_any,
    }
    if len(parsed_stdout["block_shifts"]) > 1:
        metrics["alass_split_blocks"] = len(parsed_stdout["block_shifts"])
    if rejected_reason is not None:
        metrics["output_rejected_reason"] = rejected_reason

    return metrics
