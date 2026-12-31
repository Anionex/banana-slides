"""
OpenAI SDK implementation for text generation
"""
import base64
import logging
from typing import Generator
from openai import OpenAI
from .base import get_text_output_limit, TextProvider, strip_think_tags
from config import get_config

logger = logging.getLogger(__name__)


class OpenAITextProvider(TextProvider):
    """Text generation using OpenAI SDK (compatible with Gemini via proxy)"""
    
    def __init__(self, api_key: str, api_base: str = None, model: str = "gemini-3-flash-preview"):
        """
        Initialize OpenAI text provider
        
        Args:
            api_key: API key
            api_base: API base URL (e.g., https://api.inferera.com/v1)
            model: Model name to use
        """
        config = get_config()
        self.client = OpenAI(
            api_key=api_key,
            base_url=api_base,
            timeout=config.OPENAI_TIMEOUT,  # set timeout from config
            max_retries=config.OPENAI_MAX_RETRIES  # set max retries from config
        )
        self.model = model
        self.request_timeout_seconds = config.OPENAI_TIMEOUT
        self.max_attempts = config.OPENAI_MAX_RETRIES + 1
    
    def _output_limit_params(self) -> dict:
        # OpenAI reasoning families use max_completion_tokens; compatible
        # Claude/Gemini and older chat models use max_tokens.
        model = self.model.lower().rsplit('/', 1)[-1]
        key = 'max_completion_tokens' if model.startswith(('gpt-5', 'gpt-6', 'o1', 'o3', 'o4')) else 'max_tokens'
        return {key: get_text_output_limit()}

    def generate_text(self, prompt: str, thinking_budget: int = 0) -> str:
        """
        Generate text using OpenAI SDK
        
        Args:
            prompt: The input prompt
            thinking_budget: Not used in OpenAI format, kept for interface compatibility (0 = default)
            
        Returns:
            Generated text
        """
        response = self.client.chat.completions.create(
            model=self.model,
            **self._output_limit_params(),
            messages=[
                {"role": "user", "content": prompt}
            ],
            stream=False,
        )
        return strip_think_tags(response.choices[0].message.content)

    def generate_text_stream(self, prompt: str, thinking_budget: int = 0) -> Generator[str, None, None]:
        """Stream text using OpenAI SDK with stream=True."""
        response = self.client.chat.completions.create(
            model=self.model,
            **self._output_limit_params(),
            messages=[{"role": "user", "content": prompt}],
            stream=True,
        )
        for chunk in response:
            delta = chunk.choices[0].delta if chunk.choices else None
            if delta and delta.content:
                yield delta.content

    def generate_with_image(self, prompt: str, image_path: str, thinking_budget: int = 0) -> str:
        """Generate text with image input using OpenAI-compatible chat completions."""
        with open(image_path, "rb") as image_file:
            encoded = base64.b64encode(image_file.read()).decode("ascii")

        response = self.client.chat.completions.create(
            model=self.model,
            **self._output_limit_params(),
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{encoded}"},
                        },
                    ],
                }
            ],
            stream=False,
        )

        message_content = response.choices[0].message.content
        if isinstance(message_content, str):
            return strip_think_tags(message_content)

        parts = []
        for item in message_content or []:
            text = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
            if text:
                parts.append(text)
        return strip_think_tags("\n".join(parts))
