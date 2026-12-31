"""Offline unit tests for opt-in lxmone.xyz provider support."""

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
import requests
from flask import Flask
from openai import OpenAI
from PIL import Image

from controllers import settings_controller
from controllers.settings_controller import (
    _sync_settings_to_config,
    update_settings,
)
from models.settings import Settings
from services import ai_providers
from services.ai_providers.image.openai_provider import OpenAIImageProvider
from services.ai_providers.lxmone_preset import (
    LXMONE_BASE_URL,
    LXMONE_IMAGE_MODELS,
    LXMONE_PRESET,
    LXMONE_TEXT_MODELS,
    is_lxmone_api_base,
)
from services.ai_providers.text.openai_provider import OpenAITextProvider


def _png_bytes(size=(16, 16), color=(255, 0, 0, 255)) -> bytes:
    buf = BytesIO()
    Image.new('RGBA', size, color).save(buf, format='PNG')
    return buf.getvalue()


def _b64_png(size=(16, 16), color=(255, 0, 0, 255)) -> str:
    return base64.b64encode(_png_bytes(size=size, color=color)).decode('ascii')


def _start_server(handler_cls):
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


# ---------------------------------------------------------------------------
# Preset & URL matching contract
# ---------------------------------------------------------------------------

def test_lxmone_preset_contains_only_live_models():
    assert LXMONE_BASE_URL == 'https://lxmone.xyz/v1'
    assert LXMONE_PRESET['api_base'] == 'https://lxmone.xyz/v1'
    assert LXMONE_PRESET['name'] == 'lxmone.xyz'

    image_ids = {m['id'] for m in LXMONE_IMAGE_MODELS}
    text_ids = {m['id'] for m in LXMONE_TEXT_MODELS}

    assert image_ids == {'nano-banana-3', 'seedream-5.5', 'gpt-image-2.6'}
    assert text_ids == {'gpt-6.2-sol', 'gemini-4-hydrogen', 'claude-sonnet-5-kiro'}
    assert all(m['available'] is True for m in LXMONE_IMAGE_MODELS + LXMONE_TEXT_MODELS)


@pytest.mark.parametrize(
    ('url', 'expected'),
    [
        ('https://lxmone.xyz/v1', True),
        ('https://lxmone.xyz/v1/', True),
        ('https://' + 'lxmone.xyz'.upper() + '/v1', True),
        ('http://lxmone.xyz/v1', True),
        ('https://evil-lxmone.xyz/v1', False),
        ('https://lxmone.xyz.evil.com/v1', False),
        ('https://sub.lxmone.xyz/v1', False),
        ('ftp://lxmone.xyz/v1', False),
        ('https://api.openai.com/v1', False),
        ('', False),
        (None, False),
    ],
)
def test_is_lxmone_api_base_exact_host_matching(url, expected):
    assert is_lxmone_api_base(url) is expected


# ---------------------------------------------------------------------------
# Opt-in factory & settings wiring (no default changes, strict key isolation)
# ---------------------------------------------------------------------------

def test_default_provider_format_remains_gemini(monkeypatch):
    monkeypatch.delenv('AI_PROVIDER_FORMAT', raising=False)
    assert ai_providers.get_provider_format() == 'gemini'


def test_lxmone_factory_uses_lxmone_base_and_key():
    app = Flask(__name__)
    app.config.update(
        AI_PROVIDER_FORMAT='lxmone',
        LXMONE_API_KEY='lxmone-test-key',
        LXMONE_API_BASE='',
    )
    with app.app_context():
        with patch('services.ai_providers.OpenAITextProvider') as text_cls:
            text_provider = ai_providers.get_text_provider(model='gpt-6.2-sol')
        with patch('services.ai_providers.OpenAIImageProvider') as image_cls:
            image_provider = ai_providers.get_image_provider(model='nano-banana-3')
        with patch('services.ai_providers.OpenAITextProvider') as caption_cls:
            caption_provider = ai_providers.get_caption_provider(model='gpt-6.2-sol')

    assert text_provider == text_cls.return_value
    text_cls.assert_called_once_with(
        api_key='lxmone-test-key',
        api_base='https://lxmone.xyz/v1',
        model='gpt-6.2-sol',
    )
    assert image_provider == image_cls.return_value
    image_cls.assert_called_once_with(
        api_key='lxmone-test-key',
        api_base='https://lxmone.xyz/v1',
        model='nano-banana-3',
        image_api_protocol='auto',
        image_quality='auto',
    )
    assert caption_provider == caption_cls.return_value
    caption_cls.assert_called_once_with(
        api_key='lxmone-test-key',
        api_base='https://lxmone.xyz/v1',
        model='gpt-6.2-sol',
    )


def test_lxmone_provider_does_not_fallback_to_other_provider_keys(monkeypatch):
    monkeypatch.delenv('LXMONE_API_KEY', raising=False)
    app = Flask(__name__)
    app.config.update(
        AI_PROVIDER_FORMAT='lxmone',
        GOOGLE_API_KEY='gemini-key',
        OPENAI_API_KEY='openai-key',
        VOLCENGINE_API_KEY='volc-key',
        LXMONE_API_KEY='',
    )
    with app.app_context():
        with pytest.raises(ValueError, match='AI_PROVIDER_FORMAT=lxmone'):
            ai_providers.get_text_provider(model='gpt-6.2-sol')


def test_per_model_lxmone_source_isolated_from_other_keys(monkeypatch):
    monkeypatch.delenv('LXMONE_API_KEY', raising=False)
    monkeypatch.delenv('IMAGE_API_KEY', raising=False)
    app = Flask(__name__)
    app.config.update(
        AI_PROVIDER_FORMAT='gemini',
        GOOGLE_API_KEY='gemini-key',
        OPENAI_API_KEY='openai-key',
        LXMONE_API_KEY='',
        IMAGE_API_KEY='',
        IMAGE_MODEL_SOURCE='lxmone',
    )
    with app.app_context():
        with pytest.raises(ValueError, match='lxmone.xyz'):
            ai_providers.get_image_provider(model='nano-banana-3')


def test_update_settings_accepts_lxmone_provider():
    app = Flask(__name__)
    settings = SimpleNamespace(ai_provider_format='gemini', api_key=None, api_base_url=None)
    settings.to_dict = lambda: {'ai_provider_format': settings.ai_provider_format}

    with app.app_context():
        with app.test_request_context(
            '/api/settings/', method='PUT', json={'ai_provider_format': 'lxmone'}
        ):
            with patch('controllers.settings_controller.Settings.get_settings', return_value=settings):
                with patch('controllers.settings_controller.db.session.commit'):
                    with patch('controllers.settings_controller._sync_settings_to_config'):
                        response, status_code = update_settings()

    assert status_code == 200
    assert response.get_json()['data']['ai_provider_format'] == 'lxmone'


def test_settings_to_dict_and_sync_scope_lxmone_credentials(monkeypatch):
    # Import Config inside the test so we patch the live class even if earlier
    # tests (e.g. test_app_factory.py) called importlib.reload(config).
    from config import Config as LiveConfig

    for cfg_cls in {LiveConfig, settings_controller.Config}:
        monkeypatch.setattr(cfg_cls, 'AI_PROVIDER_FORMAT', 'gemini')
        monkeypatch.setattr(cfg_cls, 'GOOGLE_API_BASE', 'https://generativelanguage.googleapis.com')
        monkeypatch.setattr(cfg_cls, 'GOOGLE_API_KEY', 'google-env-key')
        monkeypatch.setattr(cfg_cls, 'OPENAI_API_BASE', 'https://openai-env.example/v1')
        monkeypatch.setattr(cfg_cls, 'OPENAI_API_KEY', 'openai-env-key')
        monkeypatch.setattr(cfg_cls, 'LXMONE_API_BASE', 'https://lxmone.xyz/v1')
        monkeypatch.setattr(cfg_cls, 'LXMONE_API_KEY', 'lxmone-env-key')

    s = Settings(ai_provider_format='lxmone')
    data = s.to_dict()
    assert data['api_base_url'] == 'https://lxmone.xyz/v1'
    assert data['api_key_length'] == len('lxmone-env-key')

    app = Flask(__name__)
    app.config.update(
        AI_PROVIDER_FORMAT='gemini',
        GOOGLE_API_BASE='polluted',
        OPENAI_API_BASE='polluted',
        LXMONE_API_BASE='polluted',
        GOOGLE_API_KEY='polluted',
        OPENAI_API_KEY='polluted',
        LXMONE_API_KEY='polluted',
    )
    sync_settings = Settings(
        ai_provider_format='lxmone',
        api_base_url='https://lxmone.xyz/v1',
        api_key='lxmone-db-key',
    )
    with app.app_context():
        with patch('services.task_manager.sync_resource_limits'):
            with patch('services.ai_service_manager.clear_ai_service_cache'):
                _sync_settings_to_config(sync_settings)

    assert app.config['LXMONE_API_BASE'] == 'https://lxmone.xyz/v1'
    assert app.config['LXMONE_API_KEY'] == 'lxmone-db-key'
    assert app.config['GOOGLE_API_KEY'] == 'google-env-key'
    assert app.config['OPENAI_API_KEY'] == 'openai-env-key'


def test_env_activation_on_fresh_settings_and_openai_base_autodetect(monkeypatch):
    """Fresh .env setup (DB fields NULL) and OpenAI-format base URL both activate lxmone."""
    from app import _load_settings_to_config
    from config import Config as LiveConfig

    monkeypatch.setattr(LiveConfig, 'AI_PROVIDER_FORMAT', 'lxmone')
    monkeypatch.setattr(LiveConfig, 'LXMONE_API_KEY', 'env-lxmone-key')
    monkeypatch.setattr(LiveConfig, 'LXMONE_API_BASE', 'https://lxmone.xyz/v1')

    blank_settings = Settings(
        ai_provider_format=None,
        api_base_url=None,
        api_key=None,
    )
    monkeypatch.setattr(Settings, 'get_settings', staticmethod(lambda: blank_settings))

    flask_app = Flask(__name__)
    flask_app.config.from_object(LiveConfig)
    with patch('services.task_manager.sync_resource_limits'):
        _load_settings_to_config(flask_app)

    assert flask_app.config['AI_PROVIDER_FORMAT'] == 'lxmone'
    assert flask_app.config['LXMONE_API_KEY'] == 'env-lxmone-key'
    assert flask_app.config['LXMONE_API_BASE'] == 'https://lxmone.xyz/v1'

    # Existing installations using the Settings UI "OpenAI" option with
    # api_base_url=https://lxmone.xyz/v1 also get lxmone guardrails automatically.
    openai_app = Flask(__name__)
    openai_app.config.update(
        AI_PROVIDER_FORMAT='openai',
        OPENAI_API_KEY='ui-lxmone-key',
        OPENAI_API_BASE='https://lxmone.xyz/v1',
    )
    with openai_app.app_context():
        image_provider = ai_providers.get_image_provider(model='nano-banana-3')
    try:
        assert image_provider._is_lxmone() is True
        assert image_provider.client.max_retries == 0
        assert image_provider._is_native_images_api_model() is True
    finally:
        image_provider.client.close()


def test_startup_loader_restores_lxmone_without_polluting_other_providers(monkeypatch):
    from app import _load_settings_to_config

    fake = Settings(
        ai_provider_format='lxmone',
        api_base_url='https://lxmone.xyz/v1',
        api_key='db-saved-lxmone-key',
    )
    monkeypatch.setattr(Settings, 'get_settings', staticmethod(lambda: fake))

    flask_app = Flask(__name__)
    with patch('services.task_manager.sync_resource_limits'):
        _load_settings_to_config(flask_app)

    assert flask_app.config['AI_PROVIDER_FORMAT'] == 'lxmone'
    assert flask_app.config['LXMONE_API_BASE'] == 'https://lxmone.xyz/v1'
    assert flask_app.config['LXMONE_API_KEY'] == 'db-saved-lxmone-key'
    assert 'OPENAI_API_KEY' not in flask_app.config
    assert 'GOOGLE_API_KEY' not in flask_app.config


# ---------------------------------------------------------------------------
# Live image models routing & billing guardrails (single-attempt POST)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ('model', 'expected_size', 'expect_quality'),
    [
        ('nano-banana-3', '2048x1152', False),
        ('seedream-5.5', '2848x1600', False),
        ('gpt-image-2.6', '2048x1152', True),
    ],
)
def test_lxmone_live_image_models_route_to_images_generations(model, expected_size, expect_quality):
    encoded = _b64_png(size=(32, 24))
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url == httpx.URL('https://lxmone.xyz/v1/images/generations')
        assert request.headers['authorization'] == 'Bearer lxmone-secret'
        body = json.loads(request.content)
        assert body['model'] == model
        assert body['prompt'] == 'Minimalist slide hero'
        assert body['size'] == expected_size
        if expect_quality:
            assert body['quality'] == 'xhigh'
        else:
            assert 'quality' not in body
        return httpx.Response(200, json={'data': [{'b64_json': encoded}]})

    provider = OpenAIImageProvider(
        api_key='lxmone-secret',
        api_base='https://lxmone.xyz/v1',
        model=model,
        image_api_protocol='auto',
        image_quality='xhigh',
    )
    assert provider.client.max_retries == 0
    provider.client.close()

    with OpenAI(
        api_key='lxmone-secret',
        base_url='https://lxmone.xyz/v1',
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    ) as client:
        provider.client = client
        result = provider.generate_image('Minimalist slide hero', aspect_ratio='16:9', resolution='2K')

    assert isinstance(result, Image.Image)
    assert result.size == (32, 24)
    assert len(calls) == 1


@pytest.mark.parametrize('status_code', [429, 500, 502, 503])
def test_lxmone_billable_image_post_never_auto_retries(status_code):
    """Billable image POST must execute at most once even if client has retries."""
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status_code, json={'error': {'message': 'transient upstream error'}})

    provider = OpenAIImageProvider(
        api_key='lxmone-secret',
        api_base='https://lxmone.xyz/v1',
        model='nano-banana-3',
        image_api_protocol='auto',
    )
    assert provider.client.max_retries == 0
    provider.client.close()

    # Deliberately inject a client with max_retries=2 to prove single-attempt enforcement.
    with OpenAI(
        api_key='lxmone-secret',
        base_url='https://lxmone.xyz/v1',
        max_retries=2,
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    ) as client:
        provider.client = client
        with pytest.raises(Exception):
            provider.generate_image('Billable prompt', aspect_ratio='16:9', resolution='2K')

    assert len(calls) == 1


def test_lxmone_chat_protocol_image_post_also_single_attempt():
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, json={'error': {'message': 'server error'}})

    provider = OpenAIImageProvider(
        api_key='lxmone-secret',
        api_base='https://lxmone.xyz/v1',
        model='nano-banana-3',
        image_api_protocol='chat',
    )
    provider.client.close()

    with OpenAI(
        api_key='lxmone-secret',
        base_url='https://lxmone.xyz/v1',
        max_retries=2,
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    ) as client:
        provider.client = client
        with pytest.raises(Exception):
            provider.generate_image('Billable chat image', aspect_ratio='16:9', resolution='2K')

    assert len(calls) == 1


def test_non_lxmone_provider_keeps_configured_retries():
    from config import get_config

    provider = OpenAIImageProvider(
        api_key='other-key',
        api_base='https://api.openai.com/v1',
        model='gpt-image-2.6',
    )
    try:
        assert not provider._is_lxmone()
        assert provider.client.max_retries == get_config().OPENAI_MAX_RETRIES
    finally:
        provider.client.close()


# ---------------------------------------------------------------------------
# Security guardrails: cross-origin redirect auth stripping + .netrc isolation
# ---------------------------------------------------------------------------

def test_lxmone_download_strips_auth_on_cross_origin_302_redirect():
    png = _png_bytes(size=(24, 18), color=(0, 128, 255, 255))
    cdn_headers = []
    origin_headers = []

    class CdnHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            cdn_headers.append(dict(self.headers.items()))
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(png)))
            self.end_headers()
            self.wfile.write(png)

        def log_message(self, format, *args):
            return

    cdn_server, _ = _start_server(CdnHandler)
    cdn_port = cdn_server.server_address[1]

    class OriginHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            origin_headers.append(dict(self.headers.items()))
            self.send_response(302)
            self.send_header('Location', f'http://127.0.0.1:{cdn_port}/signed/image.png')
            self.end_headers()

        def log_message(self, format, *args):
            return

    origin_server, _ = _start_server(OriginHandler)
    origin_port = origin_server.server_address[1]

    try:
        with patch('services.ai_providers.image.openai_provider.OpenAI'):
            provider = OpenAIImageProvider(
                api_key='lxmone-secret',
                api_base='https://lxmone.xyz/v1',
                model='nano-banana-3',
            )

        image = provider._download_remote_image_lxmone(
            f'http://127.0.0.1:{origin_port}/v1/files/img.png',
            headers={
                'Authorization': 'Bearer lxmone-secret',
                'Proxy-Authorization': 'Basic cHJveHk6c2VjcmV0',
                'Cookie': 'session=abc',
                'X-Custom': 'keep',
            },
        )
        assert image.size == (24, 18)
        assert len(origin_headers) == 1
        assert origin_headers[0].get('Authorization') == 'Bearer lxmone-secret'
        assert len(cdn_headers) == 1
        lowered_cdn = {k.lower(): v for k, v in cdn_headers[0].items()}
        assert 'authorization' not in lowered_cdn
        assert 'proxy-authorization' not in lowered_cdn
        assert 'cookie' not in lowered_cdn
        assert lowered_cdn.get('x-custom') == 'keep'
    finally:
        origin_server.shutdown()
        origin_server.server_close()
        cdn_server.shutdown()
        cdn_server.server_close()


def test_lxmone_download_does_not_leak_netrc_credentials(tmp_path, monkeypatch):
    png = _png_bytes(size=(20, 20), color=(10, 200, 10, 255))
    received_headers = []

    class CdnHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            received_headers.append(dict(self.headers.items()))
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(png)))
            self.end_headers()
            self.wfile.write(png)

        def log_message(self, format, *args):
            return

    server, _ = _start_server(CdnHandler)
    port = server.server_address[1]

    netrc_file = tmp_path / '.netrc'
    netrc_file.write_text(
        'machine 127.0.0.1 login leaked-user password leaked-pass\n',
        encoding='utf-8',
    )
    monkeypatch.setenv('NETRC', str(netrc_file))

    try:
        def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'data': [{'url': f'http://127.0.0.1:{port}/out.png'}]})

        provider = OpenAIImageProvider(
            api_key='lxmone-secret',
            api_base='https://lxmone.xyz/v1',
            model='seedream-5.5',
        )
        provider.client.close()
        with OpenAI(
            api_key='lxmone-secret',
            base_url='https://lxmone.xyz/v1',
            http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        ) as client:
            provider.client = client
            image = provider.generate_image('a chart', aspect_ratio='16:9', resolution='2K')

        assert image.size == (20, 20)
        assert len(received_headers) == 1
        lowered = {k.lower() for k in received_headers[0]}
        assert 'authorization' not in lowered
    finally:
        server.shutdown()
        server.server_close()


def test_lxmone_download_rejects_non_http_redirect_scheme():
    class BadRedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header('Location', 'file:///etc/passwd')
            self.end_headers()

        def log_message(self, format, *args):
            return

    server, _ = _start_server(BadRedirectHandler)
    port = server.server_address[1]
    try:
        with patch('services.ai_providers.image.openai_provider.OpenAI'):
            provider = OpenAIImageProvider(
                api_key='lxmone-secret',
                api_base='https://lxmone.xyz/v1',
                model='nano-banana-3',
            )
        with pytest.raises(ValueError, match='Unsupported image download URL scheme'):
            provider._download_remote_image_lxmone(f'http://127.0.0.1:{port}/img.png')
    finally:
        server.shutdown()
        server.server_close()


def test_lxmone_download_stops_redirect_loops():
    class LoopHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header('Location', '/loop')
            self.end_headers()

        def log_message(self, format, *args):
            return

    server, _ = _start_server(LoopHandler)
    port = server.server_address[1]
    try:
        with patch('services.ai_providers.image.openai_provider.OpenAI'):
            provider = OpenAIImageProvider(
                api_key='lxmone-secret',
                api_base='https://lxmone.xyz/v1',
                model='nano-banana-3',
            )
        with pytest.raises(requests.TooManyRedirects):
            provider._download_remote_image_lxmone(f'http://127.0.0.1:{port}/loop', max_redirects=2)
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Live text models routing (gpt-6.2-sol, gemini-4-hydrogen, claude-sonnet-5-kiro)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ('model', 'limit_key'),
    [
        ('gpt-6.2-sol', 'max_completion_tokens'),
        ('gemini-4-hydrogen', 'max_tokens'),
        ('claude-sonnet-5-kiro', 'max_tokens'),
    ],
)
def test_lxmone_live_text_models_chat_completions(model, limit_key):
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url == httpx.URL('https://lxmone.xyz/v1/chat/completions')
        assert request.headers['authorization'] == 'Bearer lxmone-secret'
        body = json.loads(request.content)
        assert body['model'] == model
        assert body['stream'] is False
        assert body[limit_key] == 16384
        other_key = 'max_tokens' if limit_key == 'max_completion_tokens' else 'max_completion_tokens'
        assert other_key not in body
        return httpx.Response(
            200,
            json={
                'id': 'chatcmpl-test',
                'object': 'chat.completion',
                'created': 1700000000,
                'model': model,
                'choices': [
                    {
                        'index': 0,
                        'message': {'role': 'assistant', 'content': 'Slide outline ready'},
                        'finish_reason': 'stop',
                    }
                ],
            },
        )

    app = Flask(__name__)
    app.config['TEXT_MAX_OUTPUT_TOKENS'] = 16384
    provider = OpenAITextProvider(
        api_key='lxmone-secret',
        api_base='https://lxmone.xyz/v1',
        model=model,
    )
    provider.client.close()

    with app.app_context(), OpenAI(
        api_key='lxmone-secret',
        base_url='https://lxmone.xyz/v1',
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    ) as client:
        provider.client = client
        output = provider.generate_text('Create a 3-slide outline')

    assert output == 'Slide outline ready'
    assert len(calls) == 1


def test_lxmone_image_edit_uses_single_attempt_and_returns_image():
    encoded = _b64_png(size=(32, 24))
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url == httpx.URL('https://lxmone.xyz/v1/images/edits')
        assert request.headers['authorization'] == 'Bearer lxmone-secret'
        return httpx.Response(200, json={'data': [{'b64_json': encoded}]})

    provider = OpenAIImageProvider(
        api_key='lxmone-secret',
        api_base='https://lxmone.xyz/v1',
        model='gpt-image-2.6',
        image_api_protocol='auto',
    )
    provider.client.close()

    with OpenAI(
        api_key='lxmone-secret',
        base_url='https://lxmone.xyz/v1',
        max_retries=2,
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    ) as client:
        provider.client = client
        result = provider.generate_image(
            'Replace background with subtle grid',
            ref_images=[Image.new('RGB', (32, 24), color='blue')],
            aspect_ratio='16:9',
            resolution='1K',
        )

    assert isinstance(result, Image.Image)
    assert result.size == (32, 24)
    assert len(calls) == 1


def test_material_caption_supports_lxmone_provider(tmp_path):
    from controllers.material_controller import _generate_image_caption

    image_path = tmp_path / 'sample.png'
    Image.new('RGB', (16, 16), color='white').save(image_path)

    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='Clean slide diagram'))]
    )
    app = Flask(__name__)
    app.config.update(
        OUTPUT_LANGUAGE='en',
        AI_PROVIDER_FORMAT='lxmone',
        LXMONE_API_KEY='lxmone-secret',
        LXMONE_API_BASE='https://lxmone.xyz/v1',
        IMAGE_CAPTION_MODEL='gpt-6.2-sol',
        IMAGE_CAPTION_MODEL_SOURCE='',
    )
    with app.app_context(), patch('openai.OpenAI', return_value=client) as openai_cls:
        caption = _generate_image_caption(str(image_path))

    assert caption == 'Clean slide diagram'
    openai_cls.assert_called_once_with(
        api_key='lxmone-secret',
        base_url='https://lxmone.xyz/v1',
    )
    assert client.chat.completions.create.call_args.kwargs['model'] == 'gpt-6.2-sol'
    assert client.chat.completions.create.call_args.kwargs['stream'] is False
