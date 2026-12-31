"""Opt-in preset definitions and helpers for lxmone.xyz (OpenAI-compatible)."""

from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

LXMONE_PROVIDER_ID = 'lxmone'
LXMONE_DISPLAY_NAME = 'lxmone.xyz'
LXMONE_HOSTNAME = 'lxmone.xyz'
LXMONE_BASE_URL = 'https://lxmone.xyz/v1'

LXMONE_DEFAULT_TEXT_MODEL = 'gpt-6.2-sol'
LXMONE_DEFAULT_IMAGE_MODEL = 'nano-banana-3'
LXMONE_DEFAULT_CAPTION_MODEL = 'gpt-6.2-sol'

# Live (available: true) lxmone.xyz image models only.
LXMONE_IMAGE_MODELS: Tuple[Dict[str, object], ...] = (
    {
        'id': 'nano-banana-3',
        'pricing': '$0.0441/img',
        'available': True,
    },
    {
        'id': 'seedream-5.5',
        'pricing': '$0.0264/img',
        'available': True,
    },
    {
        'id': 'gpt-image-2.6',
        'pricing': '$0.0044/img',
        'available': True,
    },
)

# Live (available: true) lxmone.xyz text/LLM models only.
LXMONE_TEXT_MODELS: Tuple[Dict[str, object], ...] = (
    {
        'id': 'gpt-6.2-sol',
        'pricing': '$0.0441/1M in · $0.2207/1M out',
        'available': True,
    },
    {
        'id': 'gemini-4-hydrogen',
        'pricing': '$0.3309/1M in · $1.6544/1M out',
        'available': True,
    },
    {
        'id': 'claude-sonnet-5-kiro',
        'pricing': '$0.0882/1M in · $0.4411/1M out',
        'available': True,
    },
)

LXMONE_IMAGE_MODEL_IDS = frozenset(m['id'] for m in LXMONE_IMAGE_MODELS)
LXMONE_TEXT_MODEL_IDS = frozenset(m['id'] for m in LXMONE_TEXT_MODELS)

LXMONE_PRESET: Dict[str, object] = {
    'id': LXMONE_PROVIDER_ID,
    'name': LXMONE_DISPLAY_NAME,
    'api_base': LXMONE_BASE_URL,
    'protocol': 'openai',
    'default_text_model': LXMONE_DEFAULT_TEXT_MODEL,
    'default_image_model': LXMONE_DEFAULT_IMAGE_MODEL,
    'default_caption_model': LXMONE_DEFAULT_CAPTION_MODEL,
    'image_models': LXMONE_IMAGE_MODELS,
    'text_models': LXMONE_TEXT_MODELS,
}


def is_lxmone_api_base(api_base: Optional[str]) -> bool:
    """Return True only for exact http(s) URLs targeting the lxmone.xyz host."""
    raw = (api_base or '').strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    return (
        parsed.scheme.lower() in ('http', 'https')
        and (parsed.hostname or '').lower() == LXMONE_HOSTNAME
    )


def is_lxmone_image_model(model: Optional[str]) -> bool:
    """Return True when the model id is a live lxmone.xyz image model."""
    return (model or '').strip().lower() in LXMONE_IMAGE_MODEL_IDS


def is_lxmone_seedream_model(model: Optional[str]) -> bool:
    """Return True for Seedream model ids served by lxmone.xyz (e.g. seedream-5.5)."""
    return (model or '').strip().lower().startswith('seedream-')
