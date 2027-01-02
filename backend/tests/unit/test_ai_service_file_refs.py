import os

import pytest
from PIL import Image

from config import get_config
from services.ai_service import AIService
from services.prompts import get_image_generation_prompt


class FakeImageProvider:
    def __init__(self):
        self.ref_images = None
        self.calls = 0

    def generate_image(self, **kwargs):
        self.calls += 1
        self.ref_images = kwargs.get("ref_images")
        return Image.new("RGB", (4, 4), color="blue")


def _save_image(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (4, 4), color="red").save(path)


def _service(image_provider):
    return AIService(
        text_provider=object(),
        image_provider=image_provider,
        caption_provider=object(),
    )


def _use_upload_dir(monkeypatch, upload_dir):
    """Point runtime /files resolution at upload_dir (env; not fixed get_config)."""
    monkeypatch.setenv("UPLOAD_FOLDER", str(upload_dir))


def test_files_reference_blocks_sibling_prefix_traversal(monkeypatch, tmp_path, caplog):
    upload_dir = tmp_path / "uploads"
    allowed_image = upload_dir / "materials" / "ok.png"
    secret_image = tmp_path / "uploads_secret" / "flag.png"
    _save_image(allowed_image)
    _save_image(secret_image)

    _use_upload_dir(monkeypatch, upload_dir)
    image_provider = FakeImageProvider()
    service = _service(image_provider)

    result = service.generate_image(
        "prompt",
        additional_ref_images=[
            "/files/materials/ok.png",
            "/files/../uploads_secret/flag.png",
        ],
    )

    assert result is not None
    assert image_provider.ref_images is not None
    assert len(image_provider.ref_images) == 1
    assert "Path traversal attempt blocked: /files/../uploads_secret/flag.png" in caplog.text


def test_files_reference_blocks_commonpath_value_error(monkeypatch, tmp_path, caplog):
    upload_dir = tmp_path / "uploads"
    _save_image(upload_dir / "materials" / "ok.png")

    def raise_value_error(_paths):
        raise ValueError("Paths don't have the same drive")

    _use_upload_dir(monkeypatch, upload_dir)
    monkeypatch.setattr("services.ai_service.os.path.commonpath", raise_value_error)
    image_provider = FakeImageProvider()
    service = _service(image_provider)

    with pytest.raises(Exception, match="material could not be loaded: /files/materials/ok.png"):
        service.generate_image(
            "prompt",
            additional_ref_images=["/files/materials/ok.png"],
        )

    assert image_provider.calls == 0
    assert "Path traversal attempt blocked: /files/materials/ok.png" in caplog.text


def test_files_reference_blocks_symlink_escape(monkeypatch, tmp_path, caplog):
    upload_dir = tmp_path / "uploads"
    outside_image = tmp_path / "outside" / "flag.png"
    symlink_path = upload_dir / "materials" / "linked.png"
    _save_image(outside_image)
    symlink_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        os.symlink(outside_image, symlink_path)
    except (OSError, NotImplementedError):
        return

    _use_upload_dir(monkeypatch, upload_dir)
    image_provider = FakeImageProvider()
    service = _service(image_provider)

    with pytest.raises(Exception, match="material could not be loaded: /files/materials/linked.png"):
        service.generate_image(
            "prompt",
            additional_ref_images=["/files/materials/linked.png"],
        )

    assert image_provider.calls == 0
    assert "Path traversal attempt blocked: /files/materials/linked.png" in caplog.text


def test_files_reference_skips_directories(monkeypatch, tmp_path, caplog):
    upload_dir = tmp_path / "uploads"
    (upload_dir / "materials").mkdir(parents=True)

    _use_upload_dir(monkeypatch, upload_dir)
    image_provider = FakeImageProvider()
    service = _service(image_provider)

    with pytest.raises(Exception, match="material could not be loaded: /files/materials/"):
        service.generate_image(
            "prompt",
            additional_ref_images=["/files/materials/"],
        )

    assert image_provider.calls == 0
    assert "Local file not found or not a file:" in caplog.text


def test_generate_image_hard_fails_when_all_material_refs_missing(monkeypatch, tmp_path):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    _use_upload_dir(monkeypatch, upload_dir)
    image_provider = FakeImageProvider()
    service = _service(image_provider)

    missing = "/files/materials/missing.png"
    with pytest.raises(Exception, match=f"material could not be loaded: {missing}"):
        service.generate_image("prompt", additional_ref_images=[missing])

    assert image_provider.calls == 0


def test_generate_image_continues_with_partial_material_success(monkeypatch, tmp_path, caplog):
    upload_dir = tmp_path / "uploads"
    _save_image(upload_dir / "materials" / "ok.png")
    _use_upload_dir(monkeypatch, upload_dir)
    image_provider = FakeImageProvider()
    service = _service(image_provider)

    result = service.generate_image(
        "prompt",
        additional_ref_images=[
            "/files/materials/ok.png",
            "/files/materials/missing.png",
        ],
    )

    assert result is not None
    assert image_provider.ref_images is not None
    assert len(image_provider.ref_images) == 1
    assert "Local file not found or not a file:" in caplog.text


def test_resolve_additional_ref_images_drives_honest_material_prompt(monkeypatch, tmp_path):
    upload_dir = tmp_path / "uploads"
    _save_image(upload_dir / "materials" / "ok.png")
    _use_upload_dir(monkeypatch, upload_dir)
    service = _service(FakeImageProvider())

    available, failed = service.resolve_additional_ref_images(
        [
            "/files/materials/ok.png",
            "/files/materials/missing.png",
            "/files/../uploads_secret/flag.png",
        ]
    )

    assert available == ["/files/materials/ok.png"]
    assert failed == [
        "/files/materials/missing.png",
        "/files/../uploads_secret/flag.png",
    ]

    prompt = get_image_generation_prompt(
        page_desc="page",
        outline_text="outline",
        current_section="section",
        has_material_images=bool(available),
    )
    assert "额外的素材图片" in prompt

    available_none, failed_all = service.resolve_additional_ref_images(
        ["/files/materials/missing.png"]
    )
    assert available_none == []
    assert failed_all == ["/files/materials/missing.png"]
    prompt_without = get_image_generation_prompt(
        page_desc="page",
        outline_text="outline",
        current_section="section",
        has_material_images=bool(available_none),
    )
    assert "额外的素材图片" not in prompt_without


def test_resolve_additional_ref_images_prefers_flask_upload_folder_over_get_config(
    app, monkeypatch, tmp_path
):
    """Issue #703: desktop Flask UPLOAD_FOLDER must win over fixed get_config root."""
    stale_uploads = tmp_path / "project_root_uploads"
    desktop_uploads = tmp_path / "banana-slides-desktop" / "uploads"
    _save_image(desktop_uploads / "materials" / "ok.png")
    stale_uploads.mkdir()

    monkeypatch.setattr(get_config(), "UPLOAD_FOLDER", str(stale_uploads))
    monkeypatch.delenv("UPLOAD_FOLDER", raising=False)

    service = _service(FakeImageProvider())
    with app.app_context():
        monkeypatch.setitem(app.config, "UPLOAD_FOLDER", str(desktop_uploads))
        available, failed = service.resolve_additional_ref_images(
            ["/files/materials/ok.png"]
        )

    assert available == ["/files/materials/ok.png"]
    assert failed == []


def test_generate_image_uses_flask_upload_folder_when_get_config_stale(
    app, monkeypatch, tmp_path
):
    """Hard-fail must not fire when the file only exists under the runtime upload root."""
    stale_uploads = tmp_path / "project_root_uploads"
    desktop_uploads = tmp_path / "banana-slides-desktop" / "uploads"
    _save_image(desktop_uploads / "materials" / "logo.png")
    stale_uploads.mkdir()

    monkeypatch.setattr(get_config(), "UPLOAD_FOLDER", str(stale_uploads))
    monkeypatch.delenv("UPLOAD_FOLDER", raising=False)

    image_provider = FakeImageProvider()
    service = _service(image_provider)
    with app.app_context():
        monkeypatch.setitem(app.config, "UPLOAD_FOLDER", str(desktop_uploads))
        result = service.generate_image(
            "prompt",
            additional_ref_images=["/files/materials/logo.png"],
        )

    assert result is not None
    assert image_provider.calls == 1
    assert image_provider.ref_images is not None
    assert len(image_provider.ref_images) == 1


def test_extract_image_urls_keeps_parentheses_in_filename():
    text = (
        "see ![chart](/files/materials/chart (1).png) and "
        "![remote](https://example.com/a (b).jpg)"
    )
    urls = AIService.extract_image_urls_from_markdown(text)
    assert urls == [
        "/files/materials/chart (1).png",
        "https://example.com/a (b).jpg",
    ]


def test_remove_markdown_images_keeps_parentheses_in_filename():
    text = "prefix ![chart](/files/materials/chart (1).png) suffix"
    cleaned = AIService.remove_markdown_images(text)
    assert cleaned == "prefix chart suffix"
    assert "/files/" not in cleaned


def _write_truncated_png(path):
    """Valid PNG header/pixels truncated so Image.open may succeed but load() fails."""
    from io import BytesIO

    path.parent.mkdir(parents=True, exist_ok=True)
    buf = BytesIO()
    Image.new("RGB", (32, 32), color="red").save(buf, format="PNG")
    data = buf.getvalue()
    path.write_bytes(data[: max(64, len(data) // 3)])


def test_resolve_additional_ref_images_treats_corrupt_file_as_failed(
    monkeypatch, tmp_path, caplog
):
    upload_dir = tmp_path / "uploads"
    corrupt = upload_dir / "materials" / "broken.png"
    corrupt.parent.mkdir(parents=True)
    corrupt.write_bytes(b"not-an-image")
    _use_upload_dir(monkeypatch, upload_dir)
    service = _service(FakeImageProvider())

    available, failed = service.resolve_additional_ref_images(
        ["/files/materials/broken.png"]
    )

    assert available == []
    assert failed == ["/files/materials/broken.png"]
    assert "Failed to open image /files/materials/broken.png" in caplog.text


def test_resolve_additional_ref_images_treats_truncated_png_as_failed(
    monkeypatch, tmp_path, caplog
):
    upload_dir = tmp_path / "uploads"
    truncated = upload_dir / "materials" / "truncated.png"
    _write_truncated_png(truncated)
    _use_upload_dir(monkeypatch, upload_dir)
    service = _service(FakeImageProvider())

    available, failed = service.resolve_additional_ref_images(
        ["/files/materials/truncated.png"]
    )

    assert available == []
    assert failed == ["/files/materials/truncated.png"]
    assert "Failed to open image /files/materials/truncated.png" in caplog.text


def test_generate_image_hard_fails_on_unloadable_corrupt_material(
    monkeypatch, tmp_path
):
    upload_dir = tmp_path / "uploads"
    truncated = upload_dir / "materials" / "truncated.png"
    _write_truncated_png(truncated)
    _use_upload_dir(monkeypatch, upload_dir)
    image_provider = FakeImageProvider()
    service = _service(image_provider)

    with pytest.raises(
        Exception, match="material could not be loaded: /files/materials/truncated.png"
    ):
        service.generate_image(
            "prompt",
            additional_ref_images=["/files/materials/truncated.png"],
        )

    assert image_provider.calls == 0


def test_generate_image_context_refs_do_not_mask_material_hard_fail(
    monkeypatch, tmp_path
):
    """Template/context soft refs must not satisfy additional_loaded > 0."""
    upload_dir = tmp_path / "uploads"
    template = tmp_path / "template.png"
    _save_image(template)
    _use_upload_dir(monkeypatch, upload_dir)
    image_provider = FakeImageProvider()
    service = _service(image_provider)

    missing = "/files/materials/missing.png"
    with pytest.raises(Exception, match=f"material could not be loaded: {missing}"):
        service.generate_image(
            "prompt",
            additional_ref_images=[missing],
            context_ref_images=[str(template)],
        )

    assert image_provider.calls == 0


def test_edit_image_keeps_template_off_material_hard_fail_channel(
    monkeypatch, tmp_path
):
    upload_dir = tmp_path / "uploads"
    current = tmp_path / "current.png"
    template = tmp_path / "template.png"
    _save_image(current)
    _save_image(template)
    _use_upload_dir(monkeypatch, upload_dir)
    image_provider = FakeImageProvider()
    service = _service(image_provider)

    missing = "/files/materials/missing.png"
    with pytest.raises(Exception, match=f"material could not be loaded: {missing}"):
        service.edit_image(
            "brighten",
            str(current),
            additional_ref_images=[missing],
            template_image_path=str(template),
        )

    assert image_provider.calls == 0


def test_resolve_additional_ref_images_defers_remote_when_include_remote_false(
    monkeypatch, tmp_path
):
    """Request precheck must not download http(s) refs (CLI timeout bound)."""
    upload_dir = tmp_path / "uploads"
    _save_image(upload_dir / "materials" / "ok.png")
    _use_upload_dir(monkeypatch, upload_dir)
    service = _service(FakeImageProvider())

    download_calls = []

    def boom(url):
        download_calls.append(url)
        raise AssertionError(f"precheck must not download remotes: {url}")

    monkeypatch.setattr(AIService, "download_image_from_url", staticmethod(boom))

    remote_a = "https://slow.example/a.png"
    remote_b = "http://slow.example/b.png"
    available, failed = service.resolve_additional_ref_images(
        [
            remote_a,
            "/files/materials/missing.png",
            remote_b,
            "/files/materials/ok.png",
        ],
        include_remote=False,
    )

    assert available == [remote_a, remote_b, "/files/materials/ok.png"]
    assert failed == ["/files/materials/missing.png"]
    assert download_calls == []

    available_remote_only, failed_remote_only = service.resolve_additional_ref_images(
        [remote_a, remote_b],
        include_remote=False,
    )
    assert available_remote_only == [remote_a, remote_b]
    assert failed_remote_only == []
    assert download_calls == []
