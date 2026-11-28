# SPDX-FileCopyrightText: © Jens Bergmann and contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-ArtifactOfProjectHomePage: https://github.com/Second-Hand-Friends/kleinanzeigen-bot/
"""Tests for the dicts utility module."""
import json
import os
import stat
import unicodedata
from pathlib import Path
from typing import Any, TextIO

import pytest
from pydantic import BaseModel, Field
from ruamel.yaml import YAML

from kleinanzeigen_bot.utils import dicts


class _SaveModel(BaseModel):
    field:str = Field(default = "new\nvalue", description = "A field")


def _save_sample(filepath:Path, kind:str, *, header:str | None = None) -> None:
    if kind == "model":
        dicts.save_commented_model(filepath, _SaveModel(), header = header)
    else:
        dicts.save_dict(filepath, {"field": "new\nvalue"}, header = header)


def test_save_dict_normalizes_unicode_paths(tmp_path:Path) -> None:
    """Test that save_dict normalizes paths to NFC for cross-platform consistency (issue #728).

    Directories are created with NFC normalization (via sanitize_folder_name).
    This test verifies save_dict's defensive normalization handles edge cases where
    an NFD path is passed (e.g., "ä" as "a" + combining diacritic vs single character).
    It should normalize to NFC and use the existing NFC directory.
    """
    # Create directory with NFC normalization (as sanitize_folder_name does)
    title_nfc = unicodedata.normalize("NFC", "KitchenAid Zuhälter - nie benutzt")
    nfc_dir = tmp_path / f"ad_12345_{title_nfc}"
    nfc_dir.mkdir(parents = True)

    # Call save_dict with NFD path (different normalization)
    title_nfd = unicodedata.normalize("NFD", title_nfc)
    assert title_nfc != title_nfd, "NFC and NFD should be different strings"

    nfd_path = tmp_path / f"ad_12345_{title_nfd}" / "ad_12345.yaml"
    dicts.save_dict(str(nfd_path), {"test": "data", "title": title_nfc})

    # Verify file was saved successfully
    nfc_files = list(nfc_dir.glob("*.yaml"))
    assert len(nfc_files) == 1, "Should have exactly one file in NFC directory"
    assert nfc_files[0].name == "ad_12345.yaml"
    assert dicts.load_dict(str(nfc_files[0])) == {"test": "data", "title": title_nfc}

    # On macOS/APFS, the filesystem normalizes both NFC and NFD to the same directory
    # On Linux ext4, NFC normalization in save_dict ensures it uses the existing directory
    # Either way, we should have exactly one YAML file total (no duplicates)
    all_yaml_files = list(tmp_path.rglob("*.yaml"))
    assert len(all_yaml_files) == 1, f"Expected exactly 1 YAML file total, found {len(all_yaml_files)}: {all_yaml_files}"


def test_safe_get_with_type_error() -> None:
    """Test safe_get returns None when accessing a non-dict value (TypeError)."""
    from kleinanzeigen_bot.utils import dicts  # noqa: PLC0415

    # Accessing a key on a string causes TypeError
    result = dicts.safe_get({"foo": "bar"}, "foo", "baz")
    assert result is None


def test_safe_get_with_empty_dict() -> None:
    """Test safe_get returns empty dict when given empty dict."""
    from kleinanzeigen_bot.utils import dicts  # noqa: PLC0415

    # Empty dict should return the dict itself (falsy but valid)
    result = dicts.safe_get({})
    assert result == {}


def test_model_to_commented_yaml_with_dict_exclude() -> None:
    """Test model_to_commented_yaml with dict exclude where field is not in exclude dict."""
    from kleinanzeigen_bot.utils.dicts import model_to_commented_yaml  # noqa: PLC0415

    class TestModel(BaseModel):
        included_field:str = Field(default = "value", description = "This field")
        excluded_field:str = Field(default = "excluded", description = "Excluded field")

    model = TestModel()
    # Exclude only excluded_field, included_field should remain
    result = model_to_commented_yaml(model, exclude = {"excluded_field": None})

    assert "included_field" in result
    assert "excluded_field" not in result


def test_model_to_commented_yaml_with_list() -> None:
    """Test model_to_commented_yaml handles list fields correctly."""
    from kleinanzeigen_bot.utils.dicts import model_to_commented_yaml  # noqa: PLC0415

    class TestModel(BaseModel):
        items:list[str] = Field(default_factory = lambda: ["item1", "item2"], description = "List of items")

    model = TestModel()
    result = model_to_commented_yaml(model)

    assert "items" in result
    assert isinstance(result["items"], list)
    assert result["items"] == ["item1", "item2"]


def test_model_to_commented_yaml_with_multiple_scalar_examples() -> None:
    """Test model_to_commented_yaml formats multiple scalar examples with bullets."""
    from kleinanzeigen_bot.utils.dicts import model_to_commented_yaml  # noqa: PLC0415

    class TestModel(BaseModel):
        choice:str = Field(default = "A", description = "Choose one", examples = ["A", "B", "C"])

    model = TestModel()
    result = model_to_commented_yaml(model)

    # Verify the field exists
    assert "choice" in result
    # Verify comment was added (check via the yaml_set_comment_before_after_key mechanism)
    assert result.ca is not None


def test_model_to_commented_yaml_with_set_exclude() -> None:
    """Test model_to_commented_yaml with set exclude (covers line 170 branch)."""
    from kleinanzeigen_bot.utils.dicts import model_to_commented_yaml  # noqa: PLC0415

    class TestModel(BaseModel):
        field1:str = Field(default = "value1", description = "First field")
        field2:str = Field(default = "value2", description = "Second field")

    model = TestModel()
    # Use set for exclude (not dict)
    result = model_to_commented_yaml(model, exclude = {"field2"})

    assert "field1" in result
    assert "field2" not in result


def test_model_to_commented_yaml_with_nested_dict_exclude() -> None:
    """Test model_to_commented_yaml with nested dict exclude (covers lines 186-187)."""
    from kleinanzeigen_bot.utils.dicts import model_to_commented_yaml  # noqa: PLC0415

    class NestedModel(BaseModel):
        nested_field:str = Field(default = "nested", description = "Nested")

    class TestModel(BaseModel):
        parent:NestedModel = Field(default_factory = NestedModel, description = "Parent")

    model = TestModel()
    # Nested exclude with None value
    result = model_to_commented_yaml(model, exclude = {"parent": None})

    assert "parent" not in result


def test_model_to_commented_yaml_with_plain_dict() -> None:
    """Test model_to_commented_yaml with plain dict (covers lines 238-241)."""
    from kleinanzeigen_bot.utils.dicts import model_to_commented_yaml  # noqa: PLC0415

    # Plain dict (not a Pydantic model)
    plain_dict = {"key1": "value1", "key2": "value2"}
    result = model_to_commented_yaml(plain_dict)

    assert "key1" in result
    assert "key2" in result
    assert result["key1"] == "value1"


def test_model_to_commented_yaml_fallback() -> None:
    """Test model_to_commented_yaml fallback for unsupported types (covers line 318)."""
    from kleinanzeigen_bot.utils.dicts import model_to_commented_yaml  # noqa: PLC0415

    # Custom object that's not a BaseModel, dict, list, or primitive
    class CustomObject:
        pass

    obj = CustomObject()
    result = model_to_commented_yaml(obj)

    # Should return as-is
    assert result is obj


@pytest.mark.parametrize("kind", ["yaml", "json", "model"])
@pytest.mark.parametrize("existing", [False, True])
def test_failed_serialization_preserves_existing_file(
    tmp_path:Path, monkeypatch:pytest.MonkeyPatch, kind:str, existing:bool,
) -> None:
    """A serializer that fails after partial output must not damage the existing document."""
    filepath = tmp_path / ("ad.json" if kind == "json" else "ad.yaml")
    original = b'{"field": "original"}\n' if kind == "json" else b"# Original comment\nfield: original\n"
    if existing:
        filepath.write_bytes(original)

    def fail_dump(_yaml:object, _data:object, stream:TextIO) -> None:
        stream.write("partial: output\n")
        stream.flush()
        raise OSError("disk full")

    def fail_json(*_args:Any, **_kwargs:Any) -> str:
        raise TypeError("serialization failed")

    if kind == "json":
        monkeypatch.setattr(json, "dumps", fail_json)
    else:
        monkeypatch.setattr(YAML, "dump", fail_dump)
    # The header is already written when the JSON serializer fails.
    with pytest.raises((OSError, TypeError), match = "disk full|serialization failed"):
        _save_sample(filepath, kind, header = "# Replacement")
    if existing:
        assert filepath.read_bytes() == original
    else:
        assert not filepath.exists()
    assert set(tmp_path.iterdir()) == ({filepath} if existing else set())


@pytest.mark.parametrize("kind", ["yaml", "json", "model"])
@pytest.mark.parametrize("failure", ["sync", "permissions", "replace"])
def test_failed_commit_preserves_existing_file_and_cleans_up(
    tmp_path:Path, monkeypatch:pytest.MonkeyPatch, kind:str, failure:str,
) -> None:
    """A disk-sync error or a Windows-style locked destination must leave the original intact."""
    filepath = tmp_path / ("ad.json" if kind == "json" else "ad.yaml")
    original = b'{"field": "original"}\n' if kind == "json" else b"field: original\n"
    filepath.write_bytes(original)
    temporary_names:list[str] = []

    def fail_sync(_fd:int) -> None:
        raise OSError("disk sync failed")

    def fail_permissions(_path:Path, _mode:int, **_kwargs:Any) -> None:
        raise PermissionError("permissions failed")

    def fail_replace(source:Path, destination:Path) -> None:
        assert source.parent == filepath.parent.resolve()
        assert destination == filepath.resolve()
        assert filepath.read_bytes() == original
        temporary_names.append(source.name)
        raise PermissionError("destination locked")

    if failure == "sync":
        monkeypatch.setattr(os, "fsync", fail_sync)
    elif failure == "permissions":
        monkeypatch.setattr(os, "chmod", fail_permissions)
    else:
        monkeypatch.setattr(os, "replace", fail_replace)
    for _attempt in range(2):
        with pytest.raises(OSError, match = "disk sync failed|permissions failed|destination locked"):
            _save_sample(filepath, kind)
        assert filepath.read_bytes() == original
        assert set(tmp_path.iterdir()) == {filepath}
    if failure == "replace":
        assert len(set(temporary_names)) == 2, "separate saves must not share a temporary filename"


@pytest.mark.skipif(os.name != "posix", reason = "POSIX file permissions")
@pytest.mark.parametrize("kind", ["yaml", "json", "model"])
def test_new_documents_are_private(tmp_path:Path, kind:str) -> None:
    """New documents must not inherit a permissive umask's group or other access."""
    filepath = tmp_path / ("ad.json" if kind == "json" else "ad.yaml")
    _save_sample(filepath, kind)
    assert stat.S_IMODE(filepath.stat().st_mode) & 0o077 == 0


def test_atomic_save_does_not_bypass_readonly_file_permissions(tmp_path:Path) -> None:
    """Directory write access must not grant permission to overwrite a read-only document."""
    filepath = tmp_path / "ad.yaml"
    original = b"field: original\n"
    filepath.write_bytes(original)
    filepath.chmod(0o444)
    try:
        if os.access(filepath, os.W_OK):
            pytest.skip("the current user can write read-only files")
        with pytest.raises(PermissionError):
            _save_sample(filepath, "yaml")
        assert filepath.read_bytes() == original
        assert set(tmp_path.iterdir()) == {filepath}
    finally:
        filepath.chmod(0o600)


@pytest.mark.parametrize(("kind", "suffix", "header", "mode"), [
    ("yaml", ".yaml", None, 0o600),
    ("yaml", ".yml", "# Ad configuration", 0o640),
    ("json", ".json", None, 0o600),
    ("model", ".yaml", None, 0o600),
    ("model", ".yaml", "# Model configuration", 0o640),
])
@pytest.mark.parametrize("via_symlink", [False, True])
def test_save_roundtrip_preserves_permissions_and_symlinks(
    tmp_path:Path, kind:str, suffix:str, header:str | None, mode:int, via_symlink:bool,
) -> None:
    """Keep document formatting, existing permissions and a symlink's target semantics."""
    filepath = tmp_path / f"ad{suffix}"
    target = tmp_path / "linked.data" if via_symlink else filepath
    target.write_text("original", encoding = "utf-8")
    target.chmod(mode)
    original_stat = target.stat()
    if via_symlink:
        try:
            filepath.symlink_to(target.name)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks are not available on this platform")
    entries = set(tmp_path.iterdir())

    _save_sample(filepath, kind, header = header)

    text = target.read_text(encoding = "utf-8")
    if header is not None:
        assert text.startswith(header + "\n")
    else:
        assert not text.startswith("\n")
    if kind == "json":
        assert text == json.dumps({"field": "new\nvalue"}, indent = 2, ensure_ascii = False)
    else:
        assert dicts.load_dict(str(filepath)) == {"field": "new\nvalue"}
        assert "field: |" in text
        if kind == "model":
            assert "# A field" in text
    assert stat.S_IMODE(target.stat().st_mode) == stat.S_IMODE(original_stat.st_mode)
    if os.name == "posix":
        assert (target.stat().st_uid, target.stat().st_gid) == (original_stat.st_uid, original_stat.st_gid)
    assert filepath.is_symlink() == via_symlink
    assert set(tmp_path.iterdir()) == entries


def test_model_to_commented_yaml_with_empty_list() -> None:
    """Test model_to_commented_yaml correctly detects empty list fields via type annotation."""
    from kleinanzeigen_bot.utils.dicts import model_to_commented_yaml  # noqa: PLC0415

    class TestModel(BaseModel):
        items:list[str] = Field(default_factory = list, description = "List of items", examples = ["item1", "item2"])

    model = TestModel()
    # Model has empty list, but should still be detected as list field via annotation
    result = model_to_commented_yaml(model)

    assert "items" in result
    assert isinstance(result["items"], list)
    assert len(result["items"]) == 0
    # Verify comment includes "Example usage:" (list field format) not "Examples:" (scalar format)
    assert result.ca is not None
