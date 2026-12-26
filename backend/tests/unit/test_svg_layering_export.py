"""Unit tests for the SVG layering editable export."""
import base64
import io
from xml.etree import ElementTree as ET

import httpx
import pytest
from PIL import Image
from pptx import Presentation

from services.svg_layering_export import (
    LayeredSvgSlideBuilder,
    SvgLayeringClient,
    SvgLayeringError,
    build_svg_prompt,
    extract_svg_from_response,
    nearest_aspect_ratio,
    split_verbatim_lines,
)


def _png_base64(color=(30, 60, 90)):
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, "PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


SAMPLE_SVG = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="720" viewBox="0 0 1280 720">
  <defs>
    <style>.card { font-family: 'Noto Sans SC', sans-serif; }</style>
    <linearGradient id="glass" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#101428" stop-opacity="0.5"/>
      <stop offset="1" stop-color="#0b0e1e" stop-opacity="0.5"/>
    </linearGradient>
    <g id="plate">
      <image x="0" y="0" width="1280" height="720" href="data:image/png;base64,IMAGE_DATA"/>
    </g>
  </defs>
  <g id="background"><use href="#plate"/></g>
  <g id="card">
    <rect x="68" y="238" width="266" height="370" rx="20" fill="url(#glass)"/>
    <path d="M10 10 H40 V40 Z" fill="none" stroke="#60a5fa" stroke-width="2"/>
    <line x1="0" y1="0" x2="120" y2="0" stroke="#ffffff" stroke-width="1"/>
    <g class="card" text-anchor="middle">
      <text x="201" y="458" font-size="25" font-weight="700" fill="#ffffff">快速记录灵感</text>
      <text x="201" y="498" font-size="17" fill="#d8deed">
        <tspan dy="0" x="201">随时随地捕捉零散灵</tspan>
        <tspan dy="27" x="201">感，快速记录核心创意</tspan>
        <tspan dy="27" x="201">与闪光点</tspan>
      </text>
    </g>
  </g>
</svg>
""".replace("IMAGE_DATA", _png_base64())


def test_converter_builds_native_objects():
    builder = LayeredSvgSlideBuilder()
    counts = builder.add_svg(SAMPLE_SVG)
    assert counts["image"] == 1
    assert counts["text"] == 2
    assert counts["shape"] >= 3  # rect + path + line

    prs = builder.prs
    assert len(prs.slides) == 1
    assert prs.slide_width == 12192000
    assert abs(prs.slide_height - 6858000) < 2000
    slide = prs.slides[0]
    textboxes = [s for s in slide.shapes if s.has_text_frame and s.text_frame.text.strip()]
    multiline = next(s for s in textboxes if "随时随地" in s.text_frame.text)
    assert len(multiline.text_frame.paragraphs) == 3
    assert [p.text for p in multiline.text_frame.paragraphs] == [
        "随时随地捕捉零散灵", "感，快速记录核心创意", "与闪光点"]
    assert all(p.alignment is not None for p in multiline.text_frame.paragraphs)
    # gradient stop-opacity becomes an <a:alpha> on the shape fill
    rect = next(s for s in slide.shapes if s.name == "形状 1")
    assert "<a:alpha" in rect._element.xml


def test_converter_text_style_attributes():
    builder = LayeredSvgSlideBuilder()
    builder.add_svg(SAMPLE_SVG)
    slide = builder.prs.slides[0]
    title = next(s for s in slide.shapes if s.has_text_frame and s.text_frame.text == "快速记录灵感")
    run = title.text_frame.paragraphs[0].runs[0]
    assert run.font.bold is True
    assert str(run.font.color.rgb) == "FFFFFF"
    assert run.font.size is not None and run.font.size.pt > 0
    assert run.font.name == "Noto Sans SC"


def test_converter_rejects_non_svg_xml():
    builder = LayeredSvgSlideBuilder()
    with pytest.raises(ET.ParseError):
        builder.add_svg("not xml")


def _mock_response(svg: str):
    payload = {
        "candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [
                {"inlineData": {"mimeType": "image/svg+xml",
                                "data": base64.b64encode(svg.encode()).decode()}},
            ]},
        }]
    }
    return httpx.Response(200, json=payload)


def test_client_sends_svg_layering_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return _mock_response(SAMPLE_SVG)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = SvgLayeringClient("test-key", api_base="https://example.test",
                                   model="gemini-nano-banana-3", client=http_client)
        svg = client.generate(b"image-bytes", prompt=build_svg_prompt(["标题"]),
                              aspect_ratio="16:9")

    assert svg == SAMPLE_SVG
    assert seen["url"].endswith("/v1beta/models/gemini-nano-banana-3:generateContent")
    assert seen["headers"].get("x-goog-api-key") == "test-key"
    config = seen["body"]["generationConfig"]
    assert config["imageConfig"]["task"] == "SVG_LAYERING"
    assert config["imageConfig"]["aspectRatio"] == "16:9"
    assert config["imageConfig"]["imageSize"] == "2K"
    assert config["responseModalities"] == ["TEXT", "IMAGE"]
    assert seen["body"]["contents"][0]["parts"][1]["text"].endswith("标题")


def test_client_raises_when_svg_part_missing():
    payload = {"candidates": [{"finishReason": "OTHER", "content": {"parts": [
        {"inlineData": {"mimeType": "image/png", "data": "AAAA"}}]}}]}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = SvgLayeringClient("k", client=http_client)
        with pytest.raises(SvgLayeringError):
            client.generate(b"x", prompt="p")


def test_client_raises_on_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "bad imageConfig"}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = SvgLayeringClient("k", client=http_client)
        with pytest.raises(SvgLayeringError) as info:
            client.generate(b"x", prompt="p")
    assert "400" in str(info.value)


def test_helpers():
    assert nearest_aspect_ratio(1280, 720) == "16:9"
    assert nearest_aspect_ratio(1080, 1920) == "9:16"
    assert nearest_aspect_ratio(1000, 1000) == "1:1"
    assert split_verbatim_lines("--- 页面文字 ---\n第一行\n\n第二行\n--- 页面文字结束 ---") == ["第一行", "第二行"]
    assert "第一行; 第二行" in build_svg_prompt(["第一行", "第二行"])
    assert "verbatim" not in build_svg_prompt([])
    assert extract_svg_from_response({"candidates": []}) is None

def _make_export_project(app):
    from pathlib import Path

    from models import db, Page, Project
    project = Project(creation_type='idea', idea_prompt='svg layering export')
    db.session.add(project)
    db.session.flush()
    folder = Path(app.config['UPLOAD_FOLDER']) / project.id / 'pages'
    folder.mkdir(parents=True, exist_ok=True)
    image = folder / '0.png'
    Image.new('RGB', (320, 180), (1, 2, 3)).save(image)
    page = Page(project_id=project.id, order_index=0,
                generated_image_path=f'{project.id}/pages/0.png')
    page.set_description_content({'text': '--- 页面文字 ---\n标题一\n副标题\n--- 页面文字结束 ---'})
    db.session.add(page)
    db.session.commit()
    return project, page


def test_create_export_accepts_svg_layers_and_passes_verbatim_text(client, app, monkeypatch):
    import json as _json

    from models import ExportRun
    dispatched = []
    monkeypatch.setattr('services.task_manager.task_manager.submit_task',
                        lambda task_id, *_a, **_k: dispatched.append(task_id))
    project, _page = _make_export_project(app)
    response = client.post(f'/api/projects/{project.id}/export/editable-pptx',
                           json={'export_mode': 'svg_layers'})
    assert response.status_code == 200, response.get_json()
    run = ExportRun.query.filter_by(project_id=project.id).first()
    payload = _json.loads(run.request_json)
    assert payload['options']['export_mode'] == 'svg_layers'
    assert payload['pages'][0]['text'] == '标题一\n副标题'
    assert dispatched


def test_create_export_rejects_unknown_mode(client, app):
    project, _page = _make_export_project(app)
    response = client.post(f'/api/projects/{project.id}/export/editable-pptx',
                           json={'export_mode': 'bogus'})
    assert response.status_code == 400

def test_copy_block_ignores_trailing_asset_markdown():
    text = "--- 页面文字 ---\n第一行\n--- 页面文字结束 ---\n![示意图](/files/x/image.png)\n"
    assert split_verbatim_lines(text) == ["第一行"]
    assert split_verbatim_lines("只有一行") == ["只有一行"]


def test_nested_tspans_keep_their_text():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="800" height="400" viewBox="0 0 800 400">'
           '<text x="10" y="50" font-size="20" fill="#000000">Revenue '
           '<tspan font-weight="bold">$2M</tspan> YoY</text></svg>')
    builder = LayeredSvgSlideBuilder()
    builder.add_svg(svg)
    textbox = builder.prs.slides[0].shapes[0]
    assert textbox.text_frame.text == "Revenue $2M YoY"
    runs = textbox.text_frame.paragraphs[0].runs
    assert [run.text for run in runs] == ["Revenue ", "$2M", " YoY"]
    assert runs[1].font.bold is True


def test_unstyled_shape_defaults_to_black_fill():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100" viewBox="0 0 100 100">'
           '<rect x="10" y="10" width="50" height="50"/></svg>')
    builder = LayeredSvgSlideBuilder()
    counts = builder.add_svg(svg)
    assert counts["shape"] == 1
    assert "000000" in builder.prs.slides[0].shapes[0]._element.xml


def test_open_paths_stay_open_and_two_point_paths_survive():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200" viewBox="0 0 200 200">'
           '<path d="M0 0 L100 0 L100 100" fill="none" stroke="#ff0000" stroke-width="2"/>'
           '<path d="M0 0 L50 50" fill="none" stroke="#00ff00" stroke-width="2"/></svg>')
    builder = LayeredSvgSlideBuilder()
    counts = builder.add_svg(svg)
    assert counts["shape"] == 2
    for shape in builder.prs.slides[0].shapes:
        assert "a:close" not in shape._element.xml


def test_rotated_image_keeps_rotation():
    png = _png_base64()
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="400" height="400" viewBox="0 0 400 400">'
           f'<image x="100" y="100" width="200" height="200" transform="rotate(45 200 200)" '
           f'href="data:image/png;base64,{png}"/></svg>')
    builder = LayeredSvgSlideBuilder()
    counts = builder.add_svg(svg)
    assert counts["image"] == 1
    picture = builder.prs.slides[0].shapes[0]
    assert abs(picture.rotation - 45) < 0.5


def test_edited_page_does_not_pass_stale_copy(client, app, monkeypatch):
    import json as _json

    from models import db, ExportRun, PageImageVersion
    monkeypatch.setattr('services.task_manager.task_manager.submit_task',
                        lambda task_id, *_a, **_k: None)
    project, page = _make_export_project(app)
    db.session.add(PageImageVersion(page_id=page.id, image_path='v1/pages/0.png',
                                    version_number=1, is_current=False))
    db.session.add(PageImageVersion(page_id=page.id, image_path='v2/pages/0.png',
                                    version_number=2, is_current=True))
    db.session.commit()
    response = client.post(f'/api/projects/{project.id}/export/editable-pptx',
                           json={'export_mode': 'svg_layers'})
    assert response.status_code == 200, response.get_json()
    run = ExportRun.query.filter_by(project_id=project.id).first()
    payload = _json.loads(run.request_json)
    assert payload['options']['export_mode'] == 'svg_layers'
    assert payload['pages'][0].get('text', '') == ''


def _build_slide(body: str):
    builder = LayeredSvgSlideBuilder()
    counts = builder.add_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="400" '
        f'viewBox="0 0 400 400">{body}</svg>')
    return builder.prs.slides[0].shapes, counts


def _center(shape):
    scale = 12192000 / 400
    return ((shape.left + shape.width / 2) / scale, (shape.top + shape.height / 2) / scale)


@pytest.mark.parametrize("element", [
    '<rect x="100" y="150" width="200" height="100" transform="rotate(45 200 200)"/>',
    '<ellipse cx="200" cy="200" rx="100" ry="50" transform="rotate(45 200 200)"/>',
])
def test_rotated_shapes_keep_size_and_rotation(element):
    shapes, _ = _build_slide(element)
    shape = shapes[0]
    assert shape.rotation == pytest.approx(45, abs=0.1)
    assert shape.width / shape.height == pytest.approx(2, abs=0.01)
    assert _center(shape) == pytest.approx((200, 200), abs=0.1)


def test_square_rotated_by_45_degrees_is_not_dropped():
    _, counts = _build_slide(
        '<rect x="100" y="100" width="200" height="200" transform="rotate(45 200 200)"/>')
    assert counts["shape"] == 1


def test_rotated_text_keeps_rotation_and_position():
    shapes, _ = _build_slide('<text x="100" y="200" font-size="20">Diagonal</text>')
    upright = _center(shapes[0])
    shapes, _ = _build_slide(
        '<text x="100" y="200" font-size="20" transform="rotate(-90 200 200)">Diagonal</text>')
    assert shapes[0].rotation == pytest.approx(270, abs=0.1)
    # rotate(-90) about (200, 200) maps (x, y) to (y, 400 - x)
    assert _center(shapes[0]) == pytest.approx((upright[1], 400 - upright[0]), abs=0.1)


def test_mirrored_image_is_flipped_not_turned_upside_down():
    shapes, _ = _build_slide(
        '<image x="100" y="100" width="200" height="100" transform="translate(400 0) scale(-1 1)" '
        f'href="data:image/png;base64,{_png_base64()}"/>')
    assert shapes[0].rotation == 0
    assert 'flipH="1"' in shapes[0]._element.xml
    assert _center(shapes[0]) == pytest.approx((200, 150), abs=0.1)


def test_resume_reuses_converted_pages_but_not_empty_ones(tmp_path, monkeypatch):
    from services import svg_layering_export as module
    from services.export_service import ExportError
    monkeypatch.setattr('services.ai_providers._get_model_type_provider_config',
                        lambda *_a, **_k: {'format': 'gemini', 'api_key': 'k'})
    monkeypatch.setattr('services.ai_providers._resolve_setting',
                        lambda _name, default=None: default)
    images = []
    for index in range(2):
        path = tmp_path / f'{index}.png'
        Image.new('RGB', (320, 180), (index, 2, 3)).save(path)
        images.append(str(path))
    empty = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"/>'
    replies = [SAMPLE_SVG, empty, SAMPLE_SVG]
    calls = []

    def generate(_self, *_a, **_k):
        calls.append(1)
        return replies[len(calls) - 1]

    monkeypatch.setattr(module.SvgLayeringClient, 'generate', generate)
    first, second = tmp_path / 'first', tmp_path / 'second'
    with pytest.raises(ExportError):
        module.run_svg_layering_export(None, images, str(tmp_path / 'a.pptx'), None,
                                       lambda _event: None, workspace=str(first))
    result = module.run_svg_layering_export(
        None, images, str(tmp_path / 'b.pptx'), None, lambda _event: None,
        workspace=str(second), ancestors=[str(first)])
    assert result['pages'] == 2
    assert result['reused_svg_pages'] == 1
    assert len(calls) == 3  # page 1 reused, the empty page 2 requested again


@pytest.mark.parametrize("edited_after_seconds, expected", [(0, '标题一\n副标题'), (60, '')])
def test_copy_edited_after_the_image_is_not_passed(client, app, monkeypatch,
                                                   edited_after_seconds, expected):
    import json as _json
    from datetime import datetime, timedelta

    from models import db, ExportRun, PageImageVersion
    monkeypatch.setattr('services.task_manager.task_manager.submit_task',
                        lambda task_id, *_a, **_k: None)
    project, page = _make_export_project(app)
    saved_at = datetime(2026, 1, 1, 12, 0, 0)
    db.session.add(PageImageVersion(page_id=page.id, image_path='v1/pages/0.png',
                                    version_number=1, is_current=True, created_at=saved_at))
    page.updated_at = saved_at + timedelta(seconds=edited_after_seconds)
    db.session.commit()
    response = client.post(f'/api/projects/{project.id}/export/editable-pptx',
                           json={'export_mode': 'svg_layers'})
    assert response.status_code == 200, response.get_json()
    run = ExportRun.query.filter_by(project_id=project.id).first()
    payload = _json.loads(run.request_json)
    assert payload['pages'][0].get('text', '') == expected
