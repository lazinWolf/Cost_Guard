"""W3C trace context handling and span timing in the in-process tracer."""

import unittest

from fastapi.testclient import TestClient

import main
from costguard.observability import (
    ObservabilityTracer, Span, Trace, extract_w3c_trace_context, inject_w3c_trace_context,
    parse_w3c_trace_context,
)

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT = "00f067aa0ba902b7"
GOOD = f"00-{TRACE}-{PARENT}-01"


class TraceparentParsingTests(unittest.TestCase):
    def parse(self, value, **extra):
        return parse_w3c_trace_context({"traceparent": value, **extra})

    def test_valid_version_00_reports_sampled_flag(self):
        self.assertEqual(self.parse(GOOD)[:3], (TRACE, PARENT, True))
        self.assertEqual(self.parse(f"00-{TRACE}-{PARENT}-00")[:3], (TRACE, PARENT, False))
        # Only bit 0 is "sampled"; other flag bits do not change it.
        self.assertTrue(self.parse(f"00-{TRACE}-{PARENT}-03").sampled)
        self.assertFalse(self.parse(f"00-{TRACE}-{PARENT}-02").sampled)

    def test_header_name_is_case_insensitive(self):
        self.assertIsNotNone(parse_w3c_trace_context({"Traceparent": GOOD}))
        self.assertEqual(extract_w3c_trace_context({"TRACEPARENT": GOOD}), (TRACE, PARENT))

    def test_version_00_is_strict(self):
        invalid = [
            "",
            "garbage",
            "00-zz-yy-01",
            f"00-{'0' * 32}-{PARENT}-01",            # all-zero trace id
            f"00-{TRACE}-{'0' * 16}-01",             # all-zero span id
            f"00-{TRACE.upper()}-{PARENT}-01",       # uppercase hex
            f"00-{TRACE}-{PARENT}-0G",               # non-hex flags
            f"00-{TRACE}-{PARENT}-1",                # short flags
            f"00-{TRACE}-{PARENT}-01-extra",         # version 00 must be exactly 55 chars
            f"00-{TRACE}-{PARENT}-01-",
            f"00-{TRACE[:-1]}-{PARENT}-01",          # short trace id
            f"00_{TRACE}-{PARENT}-01",               # bad separator
            f"00-{TRACE}_{PARENT}-01",
            f"00-{TRACE}-{PARENT}_01",
            f"0-{TRACE}-{PARENT}-01-",
            f"FF-{TRACE}-{PARENT}-01",
        ]
        for value in invalid:
            self.assertIsNone(self.parse(value), value)

    def test_version_ff_is_rejected_even_when_well_formed(self):
        self.assertIsNone(self.parse(f"ff-{TRACE}-{PARENT}-01"))

    def test_future_versions_are_parsed_leniently(self):
        self.assertEqual(self.parse(f"01-{TRACE}-{PARENT}-01")[:3], (TRACE, PARENT, True))
        self.assertEqual(self.parse(f"cc-{TRACE}-{PARENT}-00-future-field")[:3], (TRACE, PARENT, False))
        # Extra data must be separated by '-', and the known fields must still be valid.
        self.assertIsNone(self.parse(f"01-{TRACE}-{PARENT}-01x"))
        self.assertIsNone(self.parse(f"01-{'0' * 32}-{PARENT}-01-more"))
        self.assertIsNone(self.parse(f"0x-{TRACE}-{PARENT}-01"))

    def test_surrounding_whitespace_is_tolerated(self):
        self.assertIsNotNone(self.parse(f"  {GOOD} "))


class TracestateTests(unittest.TestCase):
    def test_tracestate_is_passed_through_unchanged(self):
        state = "vendor1=opaque,rojo=00f067aa0ba902b7"
        context = parse_w3c_trace_context({"traceparent": GOOD, "tracestate": state})
        self.assertEqual(context.tracestate, state)
        self.assertIsNone(parse_w3c_trace_context({"traceparent": GOOD}).tracestate)
        self.assertIsNone(parse_w3c_trace_context({"traceparent": GOOD, "tracestate": "  "}).tracestate)

    def test_tracestate_limits(self):
        at_limit = ",".join(f"k{i}=v" for i in range(32))
        self.assertEqual(parse_w3c_trace_context({"traceparent": GOOD, "tracestate": at_limit}).tracestate, at_limit)
        too_many = ",".join(f"k{i}=v" for i in range(33))
        self.assertIsNone(parse_w3c_trace_context({"traceparent": GOOD, "tracestate": too_many}).tracestate)
        exactly_512 = "k=" + "v" * 510
        self.assertEqual(parse_w3c_trace_context({"traceparent": GOOD, "tracestate": exactly_512}).tracestate,
                         exactly_512)
        self.assertIsNone(parse_w3c_trace_context({"traceparent": GOOD, "tracestate": exactly_512 + "v"}).tracestate)

    def test_tracestate_is_ignored_without_a_valid_traceparent(self):
        self.assertIsNone(parse_w3c_trace_context({"traceparent": "bad", "tracestate": "a=b"}))
        self.assertIsNone(parse_w3c_trace_context({"tracestate": "a=b"}))


class InjectTests(unittest.TestCase):
    def test_flags_follow_sampled(self):
        self.assertEqual(inject_w3c_trace_context(TRACE, PARENT), {"traceparent": GOOD})
        self.assertEqual(inject_w3c_trace_context(TRACE, PARENT, sampled=False),
                         {"traceparent": f"00-{TRACE}-{PARENT}-00"})

    def test_tracestate_is_included_only_when_valid(self):
        self.assertEqual(inject_w3c_trace_context(TRACE, PARENT, tracestate="a=b")["tracestate"], "a=b")
        self.assertNotIn("tracestate", inject_w3c_trace_context(TRACE, PARENT, tracestate="x" * 513))
        self.assertNotIn("tracestate", inject_w3c_trace_context(TRACE, PARENT))

    def test_round_trip(self):
        headers = inject_w3c_trace_context(TRACE, PARENT, sampled=False, tracestate="a=b")
        self.assertEqual(parse_w3c_trace_context(headers), (TRACE, PARENT, False, "a=b"))


class MiddlewarePropagationTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def test_sampled_flag_and_tracestate_are_propagated(self):
        response = self.client.get("/no-such-route", headers={
            "traceparent": f"00-{TRACE}-{PARENT}-00", "tracestate": "vendor=opaque"})
        flags = response.headers["traceparent"].split("-")
        self.assertEqual((flags[1], flags[3]), (TRACE, "00"))
        self.assertNotEqual(flags[2], PARENT)  # the response names our own server span
        self.assertEqual(response.headers["tracestate"], "vendor=opaque")

    def test_repeated_tracestate_headers_are_combined(self):
        response = self.client.get("/no-such-route", headers=[
            ("traceparent", GOOD), ("tracestate", "a=1"), ("tracestate", "b=2")])
        self.assertEqual(response.headers["tracestate"], "a=1,b=2")

    def test_oversized_tracestate_is_dropped(self):
        response = self.client.get("/no-such-route", headers={
            "traceparent": GOOD, "tracestate": "k=" + "v" * 600})
        self.assertNotIn("tracestate", response.headers)
        self.assertTrue(response.headers["traceparent"].endswith("-01"))

    def test_new_trace_without_incoming_context_is_advertised_as_sampled(self):
        response = self.client.get("/no-such-route")
        self.assertTrue(response.headers["traceparent"].endswith("-01"))
        self.assertNotIn("tracestate", response.headers)

    def test_invalid_traceparent_starts_a_fresh_trace(self):
        response = self.client.get("/no-such-route", headers={"traceparent": f"ff-{TRACE}-{PARENT}-01",
                                                              "tracestate": "a=b"})
        self.assertNotEqual(response.headers["traceparent"].split("-")[1], TRACE)
        self.assertNotIn("tracestate", response.headers)


class SpanOffsetTests(unittest.TestCase):
    def test_offsets_are_relative_to_trace_start_and_never_negative(self):
        trace = Trace(trace_id="t", name="n", start_time=100.0)
        early = Span(span_id="a", trace_id="t", name="a", kind="internal", start_time=99.0, end_time=100.5)
        first = Span(span_id="b", trace_id="t", name="b", kind="internal", start_time=100.0, end_time=100.1)
        later = Span(span_id="c", trace_id="t", name="c", kind="llm", start_time=100.25, end_time=100.75)
        trace.spans = [early, first, later]
        offsets = [s["offset_ms"] for s in trace.to_dict()["spans"]]
        self.assertEqual(offsets, [0.0, 0.0, 250.0])

    def test_offset_is_unknown_for_a_span_dict_without_trace_start(self):
        span = Span(span_id="a", trace_id="t", name="a", kind="internal", start_time=1.0)
        self.assertIsNone(span.to_dict()["offset_ms"])
        self.assertEqual(span.offset_ms(0.5), 500.0)

    def test_sequential_spans_have_increasing_offsets(self):
        tracer_ = ObservabilityTracer(seed_demo=False)
        with tracer_.start_trace("t"):
            with tracer_.start_span("one"):
                pass
            with tracer_.start_span("two"):
                pass
        spans = tracer_.list_traces(limit=1)[0]["spans"]
        self.assertGreaterEqual(spans[0]["offset_ms"], 0.0)
        self.assertGreaterEqual(spans[1]["offset_ms"], spans[0]["offset_ms"])

    def test_otlp_export_times_are_consistent_with_offsets(self):
        tracer_ = ObservabilityTracer(seed_demo=False)
        trace = Trace(trace_id=TRACE, name="n", start_time=100.0)
        root = Span(span_id=PARENT, trace_id=TRACE, name="root", kind="workflow",
                    start_time=100.0, end_time=101.0)
        child = Span(span_id="b" * 16, trace_id=TRACE, name="child", kind="llm", parent_span_id=PARENT,
                     start_time=100.25, end_time=100.75)
        trace.spans = [root, child]
        exported = tracer_.export_otel([trace])["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len(exported), 2)
        for otel, span, dumped in zip(exported, trace.spans, trace.to_dict()["spans"]):
            start, end = int(otel["startTimeUnixNano"]), int(otel["endTimeUnixNano"])
            self.assertGreaterEqual(end, start)
            self.assertEqual(start, int(span.start_time * 1e9))
            self.assertEqual(end, int(span.end_time * 1e9))
            self.assertAlmostEqual((start - int(trace.start_time * 1e9)) / 1e6, dumped["offset_ms"], places=2)
        self.assertEqual(int(exported[1]["endTimeUnixNano"]) - int(exported[1]["startTimeUnixNano"]), 500_000_000)

    def test_waterfall_bars_are_positioned_by_offset_and_clamped(self):
        import re
        from costguard import web
        trace = Trace(trace_id="trc-w", name="waterfall", start_time=100.0, end_time=100.4, latency_ms=400.0)
        trace.spans = [
            Span(span_id="s1", trace_id="trc-w", name="root", kind="workflow", start_time=100.0,
                 end_time=100.4, latency_ms=400.0),
            Span(span_id="s2", trace_id="trc-w", name="mid", kind="llm", start_time=100.1,
                 end_time=100.2, latency_ms=100.0),
            Span(span_id="s3", trace_id="trc-w", name="overrun", kind="llm", start_time=100.3,
                 end_time=101.3, latency_ms=1000.0),
        ]
        tracer_ = ObservabilityTracer(seed_demo=False)
        tracer_._traces.append(trace)
        from unittest.mock import patch
        with patch.object(web, "tracer", tracer_), patch("costguard.db.is_db_online", return_value=True):
            html = TestClient(main.app).get("/observability").text
        bars = re.findall(r"margin-left: ([\d.]+)%; width: ([\d.]+)%", html)
        self.assertEqual([(float(a), float(b)) for a, b in bars], [(0.0, 100.0), (25.0, 25.0), (75.0, 25.0)])


if __name__ == "__main__":
    unittest.main()
