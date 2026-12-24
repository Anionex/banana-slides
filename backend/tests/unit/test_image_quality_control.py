from PIL import Image
import pytest

from models import Settings, db
from services.ai_service import AIService
from services.prompts import (
    IMAGE_QC_FEEDBACK_MAX_CHARS,
    IMAGE_QC_FEEDBACK_MAX_ISSUES,
    format_image_qc_reject_feedback,
)
from services.task_manager import (
    IMAGE_QUALITY_CONTROL_MAX_ATTEMPTS,
    ImageQualityControlError,
    _format_quality_review_failure,
    _get_absolute_page_index,
    generate_image_until_quality_passes,
    get_image_quality_control_enabled,
    review_image_quality,
)


class FakeReviewService:
    def __init__(self, reviews):
        self.reviews = list(reviews)
        self.calls = []

    def review_generated_slide_image(self, image_path, **kwargs):
        self.calls.append((image_path, kwargs))
        assert image_path.endswith('.jpg')
        return self.reviews.pop(0)


def _image(color='blue'):
    return Image.new('RGB', (160, 90), color=color)


def test_quality_review_uses_jpeg_temp_image_and_handles_alpha():
    ai_service = FakeReviewService([
        {'passed': True, 'issues': [], 'reason': 'Looks good'},
        {'passed': True, 'issues': [], 'reason': 'Looks good'},
    ])

    for image in [
        Image.new('RGBA', (160, 90), color=(0, 120, 255, 128)),
        Image.new('P', (160, 90), color=1),
    ]:
        result = review_image_quality(ai_service, image, 'prompt', 'description')
        assert result['passed'] is True

    assert len(ai_service.calls) == 2


def test_quality_review_uses_absolute_page_index_for_partial_generation():
    class PageLike:
        order_index = 4

    assert _get_absolute_page_index(PageLike(), 1) == 5


def test_quality_review_failure_formats_string_issues_as_one_issue():
    message = _format_quality_review_failure({
        'passed': False,
        'issues': 'bad style',
        'reason': 'Mismatch',
    })

    assert message == 'Mismatch（bad style）'


def test_format_image_qc_reject_feedback_returns_empty_for_blank_fields():
    assert format_image_qc_reject_feedback(None) == ''
    assert format_image_qc_reject_feedback({'passed': False, 'reason': '  ', 'issues': []}) == ''
    assert format_image_qc_reject_feedback({'passed': False, 'reason': '', 'issues': ['', '  ']}) == ''
    # Must not reuse the human log fallback in the model prompt.
    assert '质量控制未通过' not in format_image_qc_reject_feedback({'passed': False})


def test_format_image_qc_reject_feedback_keeps_base_authoritative_and_truncates():
    block = format_image_qc_reject_feedback({
        'passed': False,
        'reason': 'Text is unreadable',
        'issues': ['garbled title', 'broken labels'],
    })
    assert 'authoritative' in block
    assert 'Text is unreadable' in block
    assert '- garbled title' in block
    assert '- broken labels' in block

    long_issues = [f'issue-{i}-{"x" * 200}' for i in range(IMAGE_QC_FEEDBACK_MAX_ISSUES + 3)]
    truncated = format_image_qc_reject_feedback({
        'passed': False,
        'reason': 'R' * 200,
        'issues': long_issues,
    })
    assert len(truncated) <= IMAGE_QC_FEEDBACK_MAX_CHARS
    assert truncated.endswith('…')
    assert f'issue-{IMAGE_QC_FEEDBACK_MAX_ISSUES}' not in truncated


def test_settings_api_persists_and_resets_image_quality_control(client):
    response = client.get('/api/settings')
    data = response.get_json()
    assert data['success'] is True
    assert data['data']['enable_image_quality_control'] is False

    response = client.put('/api/settings', json={'enable_image_quality_control': True})
    data = response.get_json()
    assert response.status_code == 200
    assert data['data']['enable_image_quality_control'] is True

    with client.application.app_context():
        settings = Settings.get_settings()
        assert settings.enable_image_quality_control is True
        assert get_image_quality_control_enabled() is True

    response = client.post('/api/settings/reset')
    data = response.get_json()
    assert response.status_code == 200
    assert data['data']['enable_image_quality_control'] is False


def test_image_quality_control_retries_until_review_passes():
    base_prompt = 'BASE PROMPT'
    ai_service = FakeReviewService([
        {'passed': False, 'issues': ['garbled text'], 'reason': 'Text is unreadable'},
        {'passed': True, 'issues': [], 'reason': 'Looks good'},
    ])
    generated = []

    def generate(prompt):
        generated.append(prompt)
        return _image()

    result = generate_image_until_quality_passes(
        generate,
        ai_service,
        base_prompt,
        'description',
        page_data={'title': 'Demo', 'points': ['One']},
        page_index=1,
        quality_control_enabled=True,
    )

    assert result.size == (160, 90)
    assert len(generated) == 2
    assert generated[0] == base_prompt
    assert generated[1].startswith(base_prompt + '\n')
    assert 'garbled text' in generated[1]
    assert 'Text is unreadable' in generated[1]
    assert len(ai_service.calls) == 2
    assert ai_service.calls[0][1]['page_index'] == 1
    # Reviewer always judges against the original brief.
    assert ai_service.calls[0][1]['generation_prompt'] == base_prompt
    assert ai_service.calls[1][1]['generation_prompt'] == base_prompt


def test_image_quality_control_fails_without_returning_unreviewed_image():
    ai_service = FakeReviewService([
        {'passed': False, 'issues': ['bad style'], 'reason': 'Mismatch'},
        {'passed': False, 'issues': ['garbled text'], 'reason': 'Unreadable'},
        {'passed': False, 'issues': ['low quality'], 'reason': 'Artifacts'},
    ])
    generated = []

    def generate(prompt):
        generated.append(prompt)
        return _image('red')

    with pytest.raises(ImageQualityControlError, match='图片质量控制未通过'):
        generate_image_until_quality_passes(
            generate,
            ai_service,
            'prompt',
            'description',
            quality_control_enabled=True,
        )

    assert len(generated) == IMAGE_QUALITY_CONTROL_MAX_ATTEMPTS
    assert len(ai_service.calls) == IMAGE_QUALITY_CONTROL_MAX_ATTEMPTS


def test_image_quality_control_reports_latest_generation_error(monkeypatch):
    ai_service = FakeReviewService([
        {'passed': False, 'issues': ['bad style'], 'reason': 'Mismatch'},
    ])
    attempts = []

    def generate(prompt):
        attempts.append(prompt)
        if len(attempts) == 1:
            return _image('red')
        raise RuntimeError('provider timeout')

    with pytest.raises(ImageQualityControlError, match='provider timeout') as exc_info:
        generate_image_until_quality_passes(
            generate,
            ai_service,
            'prompt',
            'description',
            quality_control_enabled=True,
            max_attempts=2,
        )

    assert len(attempts) == 2
    assert len(ai_service.calls) == 1
    assert isinstance(exc_info.value.__cause__, RuntimeError)


def test_image_quality_control_keeps_prior_qc_feedback_after_generate_exception():
    base_prompt = 'BASE PROMPT'
    ai_service = FakeReviewService([
        {'passed': False, 'issues': ['garbled text'], 'reason': 'Text is unreadable'},
        {'passed': True, 'issues': [], 'reason': 'Looks good'},
    ])
    prompts = []

    def generate(prompt):
        prompts.append(prompt)
        if len(prompts) == 2:
            raise RuntimeError('transient provider error')
        return _image()

    result = generate_image_until_quality_passes(
        generate,
        ai_service,
        base_prompt,
        'description',
        quality_control_enabled=True,
        max_attempts=3,
    )

    assert result.size == (160, 90)
    assert len(prompts) == 3
    assert prompts[0] == base_prompt
    assert 'garbled text' in prompts[1]
    # Attempt after generate exception still carries the prior QC feedback.
    assert 'garbled text' in prompts[2]
    assert prompts[2].startswith(base_prompt + '\n')
    assert len(ai_service.calls) == 2
    assert all(call[1]['generation_prompt'] == base_prompt for call in ai_service.calls)


def test_image_quality_control_latest_reject_overwrites_prior_feedback():
    base_prompt = 'BASE PROMPT'
    ai_service = FakeReviewService([
        {'passed': False, 'issues': ['garbled text'], 'reason': 'Unreadable'},
        {'passed': False, 'issues': ['style drift'], 'reason': 'Wrong palette'},
        {'passed': True, 'issues': [], 'reason': 'Looks good'},
    ])
    prompts = []

    def generate(prompt):
        prompts.append(prompt)
        return _image()

    result = generate_image_until_quality_passes(
        generate,
        ai_service,
        base_prompt,
        'description',
        quality_control_enabled=True,
    )

    assert result.size == (160, 90)
    assert len(prompts) == 3
    assert prompts[0] == base_prompt
    assert 'garbled text' in prompts[1]
    assert 'Unreadable' in prompts[1]
    # Attempt 3 sees only the second reject's defects.
    assert 'style drift' in prompts[2]
    assert 'Wrong palette' in prompts[2]
    assert 'garbled text' not in prompts[2]
    assert 'Unreadable' not in prompts[2]


def test_image_quality_control_empty_reject_fields_use_base_prompt_next():
    base_prompt = 'BASE PROMPT'
    ai_service = FakeReviewService([
        {'passed': False, 'issues': [], 'reason': '   '},
        {'passed': True, 'issues': [], 'reason': 'Looks good'},
    ])
    prompts = []

    def generate(prompt):
        prompts.append(prompt)
        return _image()

    result = generate_image_until_quality_passes(
        generate,
        ai_service,
        base_prompt,
        'description',
        quality_control_enabled=True,
    )

    assert result.size == (160, 90)
    assert prompts == [base_prompt, base_prompt]
    assert '质量控制未通过' not in prompts[1]


def test_image_quality_control_disabled_keeps_current_single_attempt_behavior():
    base_prompt = 'BASE PROMPT'
    ai_service = FakeReviewService([
        {'passed': False, 'issues': ['would fail'], 'reason': 'Rejected'},
    ])
    generated = []

    def generate(prompt):
        generated.append(prompt)
        return _image()

    result = generate_image_until_quality_passes(
        generate,
        ai_service,
        base_prompt,
        'description',
        quality_control_enabled=False,
    )

    assert result.size == (160, 90)
    assert generated == [base_prompt]
    assert ai_service.calls == []


def test_quality_review_string_false_is_not_treated_as_pass(monkeypatch, tmp_path):
    image_path = tmp_path / 'slide.png'
    _image().save(image_path)
    service = AIService.__new__(AIService)

    monkeypatch.setattr(
        service,
        'generate_json_with_image',
        lambda *_args, **_kwargs: {
            'passed': 'false',
            'issues': ['garbled text'],
            'reason': 'Unreadable labels',
        },
    )

    result = service.review_generated_slide_image(
        str(image_path),
        generation_prompt='prompt',
        page_desc='description',
    )

    assert result['passed'] is False
    assert result['issues'] == ['garbled text']


def test_quality_review_accepts_list_wrapped_numeric_passed(monkeypatch, tmp_path):
    image_path = tmp_path / 'slide.png'
    _image().save(image_path)
    service = AIService.__new__(AIService)

    monkeypatch.setattr(
        service,
        'generate_json_with_image',
        lambda *_args, **_kwargs: [{
            'passed': 1,
            'issues': [],
            'reason': 'Looks good',
        }],
    )

    result = service.review_generated_slide_image(
        str(image_path),
        generation_prompt='prompt',
        page_desc='description',
    )

    assert result['passed'] is True
    assert result['reason'] == 'Looks good'


def test_quality_review_prompt_uses_generation_prompt_without_duplicate_context(monkeypatch, tmp_path):
    image_path = tmp_path / 'slide.png'
    _image().save(image_path)
    service = AIService.__new__(AIService)
    captured = {}

    def fake_generate_json_with_image(prompt, _image_path):
        captured['prompt'] = prompt
        return {'passed': True, 'issues': [], 'reason': 'Looks good'}

    monkeypatch.setattr(service, 'generate_json_with_image', fake_generate_json_with_image)

    service.review_generated_slide_image(
        str(image_path),
        generation_prompt='FULL GENERATED IMAGE PROMPT',
        page_desc='DUPLICATE PAGE DESCRIPTION',
        page_outline={'title': 'DUPLICATE OUTLINE TITLE', 'points': ['DUPLICATE POINT']},
    )

    assert 'Generation prompt:' in captured['prompt']
    assert 'FULL GENERATED IMAGE PROMPT' in captured['prompt']
    assert 'Page description:' not in captured['prompt']
    assert 'DUPLICATE PAGE DESCRIPTION' not in captured['prompt']
    assert 'Outline title:' not in captured['prompt']
    assert 'DUPLICATE OUTLINE TITLE' not in captured['prompt']
    assert 'DUPLICATE POINT' not in captured['prompt']


def test_quality_review_prompt_preserves_zero_page_index(monkeypatch, tmp_path):
    image_path = tmp_path / 'slide.png'
    _image().save(image_path)
    service = AIService.__new__(AIService)
    captured = {}

    def fake_generate_json_with_image(prompt, _image_path):
        captured['prompt'] = prompt
        return {'passed': True, 'issues': [], 'reason': 'Looks good'}

    monkeypatch.setattr(service, 'generate_json_with_image', fake_generate_json_with_image)

    service.review_generated_slide_image(
        str(image_path),
        generation_prompt='prompt',
        page_desc='description',
        page_index=0,
    )

    assert 'Page number: 0' in captured['prompt']


@pytest.fixture(autouse=True)
def clean_settings(client):
    yield
    with client.application.app_context():
        db.session.rollback()
