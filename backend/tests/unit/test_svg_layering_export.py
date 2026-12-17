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
