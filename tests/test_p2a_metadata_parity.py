"""Focused P2-A regression tests for title, alias, quality, and identity metadata parity.

Covers reproduced P2-A gaps and reference unit_test.py metadata helpers using
exclusively synthetic/generic fixtures:
  - RE_TAG_PATTERN generic release tokens and word-boundary safety
  - Title normalization, numeric sequel tokens, and season/episode helpers
  - series_aliases() reuse including originalTitle (media_titles & sync_pipeline_cards)
  - extract_quality_label() API-first precedence, bounded matching, bool/ambiguity guards
  - _movie_folder_matches_imported() remake year-conflict fail-closed & sequel protection
  - JellyfinPipelineInspector playable_movie / _aliases_for / find_series_id ID/Type/ambiguity guards
  - identity_keys() and parse_iso_date() FAR_FUTURE invariants
"""

from __future__ import annotations

import datetime
from pathlib import Path
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from toolkit.media_check import FAR_FUTURE, UTC, parse_iso_date  # noqa: E402
from toolkit.media_titles import (  # noqa: E402
    extract_canonical_title,
    extract_title_number_tokens,
    filename_mentions_episode,
    filename_mentions_season,
    matches_title,
    normalize_title,
    season_episode_from_text,
    series_aliases,
)
from toolkit.sync_cards import extract_quality_label  # noqa: E402
from toolkit.sync_media_ops import identity_keys  # noqa: E402
from toolkit.sync_pipeline_cards import JellyfinPipelineInspector, _extract_record_quality, _series_aliases  # noqa: E402
from toolkit.sync_tasks import _movie_folder_matches_imported  # noqa: E402


def _playable_movie_item(item_id: str, name: str, *, item_type: str = "Movie", pids: dict | None = None) -> dict:
    return {
        "Id": item_id,
        "Type": item_type,
        "Name": name,
        "ProviderIds": pids or {},
        "RunTimeTicks": 10**12,
        "MediaSources": [{"Size": 10**9}],
        "MediaStreams": [{"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080}],
    }


class _JfStub:
    def __init__(self, items: list[dict]) -> None:
        self.configured = True
        self._items = items

    def search_items(self, item_type: str, _term: str = "", **_kw):
        return [i for i in self._items if str(i.get("Type") or "").lower() == item_type.lower() or not i.get("Type")]


class TestP2AMetadataParity(unittest.TestCase):
    def test_canonical_tokens_and_release_boundaries(self) -> None:
        self.assertEqual(extract_canonical_title("Example.Show.German.DL.WEB-DL.x265-GRP"), "Example.Show")
        self.assertEqual(extract_canonical_title("Example.Film.BluRay.x264"), "Example.Film")
        self.assertEqual(extract_canonical_title("Example.Film.WEBRip.H264"), "Example.Film")
        self.assertEqual(extract_canonical_title("Example.Film.BDRip.1080p"), "Example.Film")
        self.assertEqual(extract_canonical_title("Example.Film.DVDRip"), "Example.Film")
        self.assertEqual(extract_canonical_title("Example.Film.HDTV"), "Example.Film")
        self.assertEqual(extract_canonical_title("Example.Film.REPACK"), "Example.Film")
        self.assertEqual(extract_canonical_title("Harbor.Light.S02E01.1080p.WEB-DL.x265-GRP"), "Harbor.Light")
        self.assertEqual(extract_canonical_title("Horizon.2021.2160p.WEB-DL"), "Horizon")
        # Word-boundary guard: never split mid-word on "Germanic" or "DLX"
        self.assertEqual(extract_canonical_title("Example.Germanic.Story"), "Example.Germanic.Story")
        self.assertEqual(extract_canonical_title("Example.DLX.Edition"), "Example.DLX.Edition")
        self.assertEqual(extract_canonical_title("Alpha II"), "Alpha II")
        self.assertEqual(extract_title_number_tokens("Alpha II"), (2,))
        self.assertEqual(extract_title_number_tokens("Chronicle Episode IV 1977"), (4, 1977))
        self.assertEqual(extract_title_number_tokens("Horizon Part Two"), ())

    def test_title_matching_and_sequel_guards(self) -> None:
        self.assertEqual(normalize_title("Café – Der Morgen (2022)"), "cafe der morgen")
        self.assertEqual(normalize_title("1917"), "1917")
        self.assertTrue(matches_title("Harbor Light", "Harbor.Light.S02E01.1080p.WEB-DL.x265-GRP"))
        self.assertTrue(matches_title("Horizon", "Horizon.2021.2160p.WEB-DL.HDR.HEVC"))
        self.assertTrue(matches_title("Alpha II", "Alpha.II.1979.German.DL.1080p.BluRay.x264"))
        self.assertFalse(matches_title("Alpha", "Alpha II"))
        self.assertFalse(matches_title("Alpha II", "Alpha 2"))
        self.assertFalse(matches_title("Horizon", "Horizon Part Two"))
        self.assertFalse(matches_title("Harbor Light", "Harbor Light Season 2"))
        self.assertTrue(matches_title("Spider-Hero: Homebound", "Spider.Hero.Homebound.2021.German.DL.1080p.WEB.x264"))
        self.assertTrue(matches_title("Signal", "/data/media/movies/Signal (2010)/"))
        self.assertFalse(matches_title("Signal", "Vector"))
        self.assertFalse(matches_title(None, "x"))
        self.assertFalse(matches_title("x", ""))

    def test_season_and_episode_helpers(self) -> None:
        self.assertEqual(season_episode_from_text("Show.S01E07.mkv"), (1, 7))
        self.assertEqual(season_episode_from_text("Show.s2e10.mkv"), (2, 10))
        self.assertIsNone(season_episode_from_text("Show.2021.mkv"))
        self.assertTrue(filename_mentions_season("Show.S03E01", 3))
        self.assertTrue(filename_mentions_season("Show Season 3 Complete", 3))
        self.assertTrue(filename_mentions_season("Show Staffel 03", 3))
        self.assertFalse(filename_mentions_season("Show.S02E01", 1))
        self.assertFalse(filename_mentions_season("Show.S13E01", 3))
        self.assertTrue(filename_mentions_episode("Show.S01E01.1080p.mkv", 1, 1))
        self.assertFalse(filename_mentions_episode("Show.S01E10.1080p.mkv", 1, 1))
        self.assertFalse(filename_mentions_episode("Show.S01.E10.1080p.mkv", 1, 1))
        self.assertTrue(filename_mentions_episode("Show.S01.E10.1080p.mkv", 1, 10))
        self.assertTrue(filename_mentions_episode("Show.S01E01E02.1080p.mkv", 1, 2))
        self.assertFalse(filename_mentions_episode("Show.S02.E05.1080p.mkv", 1, 5))
        self.assertTrue(filename_mentions_episode("Show.S01.Complete.1080p.mkv", 1, 3))

    def test_series_aliases_original_title_and_pipeline_reuse(self) -> None:
        item = {
            "title": "Localized Show",
            "originalTitle": "Original Show Title",
            "cleanTitle": "localizedshow",
            "sortTitle": "localized show sort",
            "alternateTitles": [{"title": "Alternate Show"}, {"title": 123}, "ignored"],
        }
        core_aliases = series_aliases(item)
        self.assertTrue({"Localized Show", "Original Show Title", "localizedshow", "Alternate Show"}.issubset(core_aliases))
        pipe_aliases = _series_aliases(item)
        self.assertTrue(
            {"Localized Show", "Original Show Title", "localizedshow", "localized show sort", "Alternate Show"}.issubset(
                pipe_aliases
            )
        )

    def test_quality_label_api_precedence_and_boundaries(self) -> None:
        # API resolution/quality_name takes strict precedence over conflicting filename hints
        self.assertEqual(
            extract_quality_label("Film.2160p.WEB-DL.x265", quality_name="Bluray-1080p", resolution=1080),
            "1080p / HEVC",
        )
        self.assertEqual(
            extract_quality_label("Film.1080p.WEB-DL", quality_name="SDTV", resolution=480),
            "SDTV",
        )
        self.assertEqual(
            extract_quality_label("Film.1080p.WEB-DL.x265", quality_name="SDTV", resolution=480),
            "SDTV / HEVC",
        )
        self.assertEqual(
            extract_quality_label("Film.2160p.mkv", quality_name="WEBDL-1080p", resolution=0),
            "1080p",
        )
        # Fallback to filename only when API quality is absent or explicitly "Unknown"
        self.assertEqual(extract_quality_label("Film.2160p.mkv", quality_name="Unknown", resolution=0), "2160p")
        self.assertEqual(extract_quality_label("Example.Feature.2025.2160p.DV.HEVC"), "2160p / Dolby Vision / HEVC")
        self.assertEqual(extract_quality_label("Film.1080p.BluRay.x264", resolution=True), "1080p / H.264")  # type: ignore[arg-type]
        # Bounded tokens & ambiguous/empty fail-closed
        self.assertEqual(extract_quality_label("Film.4kb.sample.mkv"), "unknown")
        self.assertEqual(extract_quality_label("Film.1080p.2160p.mkv"), "unknown")
        self.assertEqual(extract_quality_label("no tags"), "unknown")
        # Pipeline wrapper uses API-first quality metadata
        self.assertEqual(
            _extract_record_quality(
                [{"title": "Film.2160p.x265", "quality": {"quality": {"name": "Bluray-1080p", "resolution": 1080}}}]
            ),
            "1080p / HEVC",
        )

    def test_movie_folder_matches_imported_year_and_sequel_safe(self) -> None:
        remake_2024 = {"title": "Example Film", "year": 2024, "hasFile": True, "alternateTitles": []}
        self.assertFalse(_movie_folder_matches_imported(remake_2024, "Example.Film.1995.1080p.BluRay"))
        self.assertTrue(_movie_folder_matches_imported(remake_2024, "Example.Film.2024.1080p.BluRay"))
        self.assertFalse(_movie_folder_matches_imported(dict(remake_2024, hasFile=False), "Example.Film.2024.1080p.BluRay"))
        self.assertTrue(_movie_folder_matches_imported(dict(remake_2024, year=True), "Example.Film.1080p.BluRay"))

        # Multi-year title matches when movie year appears among folder years
        dual_year = {"title": "2001 A Space Tale", "year": 1968, "hasFile": True, "alternateTitles": []}
        self.assertTrue(_movie_folder_matches_imported(dual_year, "2001.A.Space.Tale.1968.1080p.BluRay"))

        # Sequel protection stays strictly fail-closed
        part2 = {"title": "Horizon: Part Two", "cleanTitle": "horizonparttwo", "year": 2024, "hasFile": True, "alternateTitles": []}
        self.assertFalse(_movie_folder_matches_imported(part2, "Horizon.2021.1080p.BluRay"))
        no_num = {"title": "Harbor Heroes: Civil Clash", "year": 2016, "hasFile": True, "alternateTitles": []}
        self.assertFalse(_movie_folder_matches_imported(no_num, "Harbor.Heroes.3.Civil.Clash.2016.1080p.BluRay"))
        self.assertFalse(_movie_folder_matches_imported(no_num, "Harbor.Heroes.Civil.Clash.2022.1080p.BluRay"))

    def test_pipeline_matcher_ids_mediatype_and_ambiguity_fail_closed(self) -> None:
        # playable_movie: rejects wrong Type & conflicting Tmdb/Imdb; picks exact ID match; fails closed on ambiguity
        items = [
            _playable_movie_item("ser_wrong", "Echoes", item_type="Series", pids={"Tmdb": "101"}),
            _playable_movie_item("m_conflict", "Echoes", pids={"Tmdb": "999", "Imdb": "tt0009999"}),
            _playable_movie_item("m_exact", "Echoes", pids={"Tmdb": "101", "Imdb": "tt0000101"}),
        ]
        lookup = JellyfinPipelineInspector(_JfStub(items), sonarr=None)
        picked = lookup.playable_movie("Echoes", tmdb_id=101, imdb_id="tt0000101")
        self.assertIsNotNone(picked)
        self.assertEqual(picked["Id"], "m_exact")
        # Conflicting ID only -> None (never falls back to homonymous title)
        lookup_conf = JellyfinPipelineInspector(_JfStub([items[1]]), sonarr=None)
        self.assertIsNone(lookup_conf.playable_movie("Echoes", tmdb_id=101))
        # Two un-ID'd homonymous movies -> None (ambiguous fail-closed)
        amb = [_playable_movie_item("m1", "Echoes"), _playable_movie_item("m2", "Echoes")]
        self.assertIsNone(JellyfinPipelineInspector(_JfStub(amb), sonarr=None).playable_movie("Echoes"))

        # _aliases_for: rejects conflicting tvdbId, honors originalTitle, fails closed on ambiguity
        sonarr_shows = [
            {"id": 1, "tvdbId": 500, "title": "Homonym Show", "originalTitle": "Wrong Original"},
            {"id": 2, "tvdbId": 600, "title": "Homonym Show", "originalTitle": "Right Original"},
        ]
        aliases_exact = lookup._aliases_for("Homonym Show", 600, sonarr_shows)
        self.assertIn("Right Original", aliases_exact)
        self.assertNotIn("Wrong Original", aliases_exact)
        aliases_amb = lookup._aliases_for("Homonym Show", None, sonarr_shows)
        self.assertEqual(aliases_amb, {"Homonym Show"})

        # find_series_id: ignores Movie type & conflicting Tvdb; fails closed on ambiguity
        jf_series = [
            {"Id": "mov_1", "Type": "Movie", "Name": "Homonym Show", "ProviderIds": {"Tvdb": "600"}},
            {"Id": "s_bad", "Type": "Series", "Name": "Homonym Show", "ProviderIds": {"Tvdb": "500"}},
            {"Id": "s_ok", "Type": "Series", "Name": "Right Original", "ProviderIds": {"Tvdb": "600"}},
        ]
        s_lookup = JellyfinPipelineInspector(_JfStub(jf_series), sonarr=None)
        self.assertEqual(s_lookup.find_series_id("Homonym Show", 600, sonarr_series=sonarr_shows), "s_ok")
        self.assertIsNone(
            JellyfinPipelineInspector(_JfStub([jf_series[1]]), sonarr=None).find_series_id("Homonym Show", 600, sonarr_series=[])
        )
        self.assertIsNone(
            JellyfinPipelineInspector(
                _JfStub([{"Id": "s1", "Type": "Series", "Name": "Twin"}, {"Id": "s2", "Type": "Series", "Name": "Twin"}]),
                sonarr=None,
            ).find_series_id("Twin")
        )

    def test_identity_keys_and_parse_iso_date_far_future(self) -> None:
        keys = identity_keys({"tmdbId": 27205, "imdbId": "tt1375666", "path": "/data/media/movies/Signal (2010)/"})
        self.assertEqual(
            keys,
            {
                "provider:tmdb:27205",
                "provider:imdb:tt1375666",
                "path:/data/media/movies/signal (2010)",
            },
        )
        keys_upper = identity_keys({"ProviderIds": {"Tmdb": "27205", "Imdb": "TT1375666"}, "Path": "/x/y/../z"})
        self.assertEqual(keys_upper, {"provider:tmdb:27205", "provider:imdb:tt1375666", "path:/x/z"})
        self.assertEqual(identity_keys({"tmdbId": 0, "ProviderIds": {"Tmdb": "5"}}), {"provider:tmdb:5"})
        self.assertEqual(identity_keys(None), set())

        self.assertEqual(parse_iso_date("2024-01-02T03:04:05Z"), datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC))
        self.assertEqual(parse_iso_date(None), FAR_FUTURE)
        self.assertEqual(parse_iso_date("garbage"), FAR_FUTURE)


if __name__ == "__main__":
    unittest.main()
