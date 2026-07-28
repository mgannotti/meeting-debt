"""Tests for the shared transcript normalizer.

Four skills in this pack read transcripts. If this module is wrong about one
input shape, four detectors are quietly wrong with it — so the shapes are
tested against what Graph, Teams VTT export, and humans actually produce.
"""

from __future__ import annotations

import json

import pytest

from scoutkit.io import EvidenceError
from scoutkit.meetings import (
    Transcript,
    Utterance,
    iter_sentences,
    load_transcript,
    normalize_speaker,
    parse_graph_segments,
    parse_speaker_text,
    parse_transcript,
    parse_vtt,
)


class TestNormalizeSpeaker:
    def test_a_plain_name_is_kept(self):
        assert normalize_speaker("Alex Chen") == "Alex Chen"

    def test_whitespace_is_collapsed(self):
        assert normalize_speaker("  Alex   Chen \n") == "Alex Chen"

    def test_graph_nests_the_name_under_user(self):
        assert normalize_speaker({"user": {"displayName": "Dana Reed", "id": "abc"}}) == "Dana Reed"

    def test_a_doubly_nested_identity_is_still_found(self):
        assert normalize_speaker({"from": {"user": {"displayName": "Sam Ortiz"}}}) == "Sam Ortiz"

    def test_placeholder_labels_are_not_treated_as_people(self):
        for label in ("Unknown", "unknown speaker", "Speaker", "n/a", "-", ""):
            assert normalize_speaker(label) is None, label

    def test_a_missing_speaker_is_none_not_a_guess(self):
        assert normalize_speaker(None) is None
        assert normalize_speaker({}) is None
        assert normalize_speaker(42) is None

    def test_zero_width_characters_are_stripped(self):
        assert normalize_speaker("Alex\u200b Chen") == "Alex Chen"


class TestGraphSegments:
    def test_the_documented_segment_shape_is_read(self):
        payload = [
            {"speaker": "Alex Chen", "text": "We should ship Friday.", "startSeconds": 0, "endSeconds": 4},
            {"speaker": "Dana Reed", "text": "Agreed.", "startSeconds": 4, "endSeconds": 6},
        ]
        transcript = parse_graph_segments(payload)
        assert len(transcript) == 2
        assert transcript.speakers == ("Alex Chen", "Dana Reed")
        assert transcript.utterances[0].duration == 4

    def test_a_wrapping_object_with_a_segments_key_is_unwrapped(self):
        payload = {"subject": "Design sync", "segments": [{"speaker": "A", "text": "hello"}]}
        transcript = parse_graph_segments(payload)
        assert transcript.title == "Design sync"
        assert len(transcript) == 1

    @pytest.mark.parametrize("key", ["segments", "utterances", "entries", "transcript", "lines", "items", "value"])
    def test_every_documented_collection_key_is_accepted(self, key):
        assert len(parse_graph_segments({key: [{"speaker": "A", "text": "hi"}]})) == 1

    def test_the_nested_from_identity_is_used_when_speaker_is_absent(self):
        payload = [{"from": {"user": {"displayName": "Sam Ortiz"}}, "text": "hi"}]
        assert parse_graph_segments(payload).speakers == ("Sam Ortiz",)

    def test_offsets_may_be_clock_strings(self):
        payload = [{"speaker": "A", "text": "hi", "start": "00:01:30", "end": "00:01:35.5"}]
        utterance = parse_graph_segments(payload).utterances[0]
        assert utterance.start == 90
        assert utterance.end == 95.5

    def test_offsets_may_be_iso_durations(self):
        payload = [{"speaker": "A", "text": "hi", "start": "PT1M30S", "end": "PT2M"}]
        utterance = parse_graph_segments(payload).utterances[0]
        assert utterance.start == 90
        assert utterance.end == 120

    def test_a_duration_field_substitutes_for_a_missing_end(self):
        payload = [{"speaker": "A", "text": "hi", "start": 10, "duration": 5}]
        assert parse_graph_segments(payload).utterances[0].end == 15

    def test_empty_text_segments_are_dropped_not_counted_as_turns(self):
        payload = [{"speaker": "A", "text": ""}, {"speaker": "A", "text": "real"}]
        assert len(parse_graph_segments(payload)) == 1

    def test_indexes_are_contiguous_after_dropping_empties(self):
        payload = [{"speaker": "A", "text": ""}, {"speaker": "A", "text": "x"}, {"speaker": "B", "text": "y"}]
        assert [u.index for u in parse_graph_segments(payload)] == [0, 1]

    def test_bare_strings_are_accepted_as_unattributed_turns(self):
        transcript = parse_graph_segments(["a decision was made", "another line"])
        assert len(transcript) == 2
        assert not transcript.attributed

    def test_html_tags_in_text_are_stripped(self):
        payload = [{"speaker": "A", "text": "<p>ship it</p>"}]
        assert parse_graph_segments(payload).utterances[0].text == "ship it"

    def test_an_object_without_a_segment_list_is_an_evidence_error(self):
        with pytest.raises(EvidenceError):
            parse_graph_segments({"subject": "no segments here"})

    def test_a_scalar_payload_is_an_evidence_error(self):
        with pytest.raises(EvidenceError):
            parse_graph_segments(7)

    def test_a_non_object_segment_is_an_evidence_error(self):
        with pytest.raises(EvidenceError):
            parse_graph_segments([["not", "an", "object"]])

    def test_a_negative_offset_is_rejected_rather_than_used(self):
        payload = [{"speaker": "A", "text": "hi", "start": -5}]
        assert parse_graph_segments(payload).utterances[0].start is None


class TestVtt:
    VTT = """WEBVTT

1
00:00:00.000 --> 00:00:04.000
<v Alex Chen>We should ship Friday.

2
00:00:04.000 --> 00:00:06.500
<v Dana Reed>Agreed, but not before QA signs off.
"""

    def test_voice_tags_attribute_the_turn(self):
        transcript = parse_vtt(self.VTT)
        assert transcript.speakers == ("Alex Chen", "Dana Reed")
        assert transcript.source_format == "vtt"

    def test_cue_timings_become_offsets(self):
        first = parse_vtt(self.VTT).utterances[0]
        assert first.start == 0
        assert first.end == 4

    def test_cue_identifiers_are_not_treated_as_speech(self):
        assert len(parse_vtt(self.VTT)) == 2

    def test_a_colon_labeled_cue_is_attributed(self):
        vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nSam Ortiz: let's revisit that.\n"
        assert parse_vtt(vtt).speakers == ("Sam Ortiz",)

    def test_a_multi_line_cue_is_joined_into_one_turn(self):
        vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:05.000\n<v A>first part\nsecond part\n"
        transcript = parse_vtt(vtt)
        assert len(transcript) == 1
        assert transcript.utterances[0].text == "first part second part"

    def test_note_blocks_are_ignored(self):
        vtt = "WEBVTT\n\nNOTE this is metadata\n\n00:00:01.000 --> 00:00:02.000\n<v A>hi\n"
        assert len(parse_vtt(vtt)) == 1

    def test_an_untagged_cue_stays_unattributed(self):
        vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nthe room agreed\n"
        transcript = parse_vtt(vtt)
        assert transcript.utterances[0].speaker is None
        assert not transcript.attributed


class TestSpeakerText:
    def test_simple_labeled_lines_are_read(self):
        transcript = parse_speaker_text("Alex: we ship Friday.\nDana: agreed.")
        assert transcript.speakers == ("Alex", "Dana")

    def test_a_wrapped_continuation_line_joins_the_previous_turn(self):
        transcript = parse_speaker_text("Alex: we ship Friday\nand not before.")
        assert len(transcript) == 1
        assert transcript.utterances[0].text == "we ship Friday and not before."

    def test_a_leading_clock_prefix_does_not_swallow_the_speaker(self):
        transcript = parse_speaker_text("0:03:12 Alex Chen: we ship Friday.")
        assert transcript.speakers == ("Alex Chen",)
        assert transcript.utterances[0].start == 192

    def test_a_bracketed_clock_prefix_is_also_handled(self):
        transcript = parse_speaker_text("[00:01:00] Dana Reed: agreed.")
        assert transcript.speakers == ("Dana Reed",)
        assert transcript.utterances[0].start == 60

    def test_a_url_is_not_mistaken_for_a_speaker_label(self):
        transcript = parse_speaker_text("see https://example.com/thing for detail")
        assert transcript.utterances[0].speaker is None

    def test_a_long_clause_before_a_colon_is_not_a_speaker(self):
        line = "the thing we agreed on in the previous meeting about the rollout plan was this: ship it"
        assert parse_speaker_text(line).utterances[0].speaker is None

    def test_unlabeled_prose_is_one_unattributed_turn(self):
        transcript = parse_speaker_text("we agreed to ship on Friday")
        assert len(transcript) == 1
        assert not transcript.attributed


class TestSniffing:
    def test_json_is_routed_to_the_graph_parser(self):
        raw = json.dumps([{"speaker": "A", "text": "hi"}])
        assert parse_transcript(raw).source_format == "graph"

    def test_a_webvtt_header_is_routed_to_the_vtt_parser(self):
        assert parse_transcript("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v A>hi\n").source_format == "vtt"

    def test_cue_timings_alone_are_enough_to_detect_vtt(self):
        assert parse_transcript("00:00:01.000 --> 00:00:02.000\n<v A>hi\n").source_format == "vtt"

    def test_anything_else_is_treated_as_speaker_text(self):
        assert parse_transcript("A: hi").source_format == "text"

    def test_an_empty_transcript_is_an_evidence_error(self):
        with pytest.raises(EvidenceError):
            parse_transcript("   \n  ")

    def test_malformed_json_is_an_evidence_error_not_a_text_fallback(self):
        with pytest.raises(EvidenceError):
            parse_transcript('[{"speaker": "A", ')


class TestTranscriptProperties:
    def build(self) -> Transcript:
        return parse_graph_segments([
            {"speaker": "Alex", "text": "one two three", "start": 0, "end": 6},
            {"speaker": "Dana", "text": "four five", "start": 6, "end": 10},
            {"text": "unattributed aside", "start": 10, "end": 11},
            {"speaker": "Alex", "text": "six", "start": 11, "end": 14},
        ])

    def test_speakers_are_ordered_by_first_appearance(self):
        assert self.build().speakers == ("Alex", "Dana")

    def test_partial_attribution_is_reported_honestly(self):
        transcript = self.build()
        assert transcript.attributed
        assert not transcript.fully_attributed
        assert transcript.unattributed_turns == 1

    def test_speaking_seconds_sum_only_attributed_time(self):
        assert self.build().speaking_seconds() == {"Alex": 9.0, "Dana": 4.0}

    def test_word_and_turn_counts_are_per_speaker(self):
        transcript = self.build()
        assert transcript.word_counts() == {"Alex": 4, "Dana": 2}
        assert transcript.turn_counts() == {"Alex": 2, "Dana": 1}

    def test_duration_spans_first_start_to_last_end(self):
        assert self.build().duration == 14

    def test_an_untimed_transcript_reports_no_duration_rather_than_zero(self):
        transcript = parse_speaker_text("A: hi\nB: hello")
        assert transcript.duration is None
        assert transcript.speaking_seconds() == {}
        assert not transcript.timed

    def test_an_end_before_its_start_yields_no_duration(self):
        assert Utterance(index=0, text="x", start=10, end=4).duration is None

    def test_total_words_counts_every_turn(self):
        assert self.build().total_words == 3 + 2 + 2 + 1

    def test_the_dict_form_states_what_the_evidence_lacks(self):
        payload = self.build().to_dict()
        assert payload["attributed"] is True
        assert payload["unattributed_turns"] == 1
        assert payload["source_format"] == "graph"


class TestLoading:
    def test_a_file_is_read_and_titled_from_its_name(self, tmp_path):
        path = tmp_path / "design-sync.txt"
        path.write_text("Alex: hi", encoding="utf-8")
        assert load_transcript(path).title == "design-sync"

    def test_an_embedded_subject_wins_over_the_filename(self, tmp_path):
        path = tmp_path / "raw.json"
        path.write_text(json.dumps({"subject": "Q3 planning", "segments": [{"text": "hi"}]}), encoding="utf-8")
        assert load_transcript(path).title == "Q3 planning"

    def test_a_missing_file_is_an_evidence_error(self, tmp_path):
        with pytest.raises(EvidenceError):
            load_transcript(tmp_path / "absent.vtt")

    def test_a_file_with_no_usable_turns_is_an_evidence_error(self, tmp_path):
        path = tmp_path / "empty.json"
        path.write_text(json.dumps([{"speaker": "A", "text": ""}]), encoding="utf-8")
        with pytest.raises(EvidenceError):
            load_transcript(path)


class TestSentences:
    def test_terminators_split_an_utterance(self):
        assert list(iter_sentences("We ship Friday. QA signs off first! Right?")) == [
            "We ship Friday.", "QA signs off first!", "Right?",
        ]

    def test_unpunctuated_speech_stays_one_sentence(self):
        assert list(iter_sentences("so then we decided to ship it")) == ["so then we decided to ship it"]

    def test_empty_input_yields_nothing(self):
        assert list(iter_sentences("")) == []
