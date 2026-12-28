from __future__ import annotations

from pathlib import Path

from factory_graph import language


def test_language_setting_persists_and_falls_back_to_system_locale(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    assert language.lang_for_locale("es-AR") == "es"
    assert language.lang_for_locale("en_US.UTF-8") == "en"
    assert language.lang_for_locale(None) == "en"
    assert language.read_language(config, {"LANG": "es_AR.UTF-8"}) == "es"
    assert language.read_language(config, {"LANG": "en_US.UTF-8"}) == "en"
    assert language.read_language(config, {"LANG": "fr_FR.UTF-8"}) == "en"
    language.write_language(config, "en")
    assert language.read_language(config, {"LANG": "es_AR.UTF-8"}) == "en"
    language.write_language(config, "es")
    assert language.read_language(config, {"LANG": "en_US.UTF-8"}) == "es"
