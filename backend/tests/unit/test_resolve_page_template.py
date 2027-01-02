"""Unit tests for resolve_page_template priority chain (Phase E, PRD §13)."""
import io
import uuid

import pytest
from PIL import Image


@pytest.fixture
def stub_submit_task(monkeypatch):
    calls = []

    def _record(task_id, func, *args, **kwargs):
        calls.append({
            'task_id': task_id,
            'func': func.__name__,
            'args': args,
            'kwargs': kwargs,
        })

    from services import task_manager as tm
    monkeypatch.setattr(tm.task_manager, 'submit_task', _record)
    return calls


def _png_bytes():
    img = Image.new('RGB', (32, 24), color=(180, 60, 200))
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return buf


def _make_project(client) -> str:
    return client.post('/api/projects', json={
        'creation_type': 'idea', 'idea_prompt': 'resolve test',
    }).get_json()['data']['project_id']


def _upload_asset(client, project_id):
    return client.post(
        f'/api/projects/{project_id}/template-assets',
        data={'image': (_png_bytes(), 'a.png')},
        content_type='multipart/form-data',
    ).get_json()['data']['asset']['id']


def test_resolve_priority_1_page_asset_wins(client, stub_submit_task, app):
    """page.template_asset_id beats project.template_image_path."""
    from services.task_manager import resolve_page_template
    from services.file_service import FileService
    from models import db, Project, Page, ProjectTemplateAsset

    project_id = _make_project(client)
    asset_id = _upload_asset(client, project_id)

    with app.app_context():
        proj = Project.query.get(project_id)
        proj.template_image_path = 'projects/legacy/template.png'  # legacy fallback
        proj.template_style = 'legacy style'
        page = Page(id=str(uuid.uuid4()), project_id=project_id, order_index=0,
                    template_asset_id=asset_id, template_style_text='page style')
        db.session.add(page)
        db.session.commit()
        page = Page.query.get(page.id)
        proj = Project.query.get(project_id)

        fs = FileService(app.config['UPLOAD_FOLDER'])
        image_path, style_text = resolve_page_template(page, proj, fs)

        asset = ProjectTemplateAsset.query.get(asset_id)
        assert image_path is not None
        assert image_path.endswith(asset.image_path.split('/')[-1])
        assert style_text == 'page style'  # page wins over project


def test_resolve_priority_2_page_style_only_when_no_asset(
        client, stub_submit_task, app):
    """Style-only page: image_path None, style_text from page."""
    from services.task_manager import resolve_page_template
    from services.file_service import FileService
    from models import db, Project, Page

    project_id = _make_project(client)

    with app.app_context():
        proj = Project.query.get(project_id)
        page = Page(id=str(uuid.uuid4()), project_id=project_id, order_index=0,
                    template_asset_id=None, template_style_text='just words')
        db.session.add(page)
        db.session.commit()
        page = Page.query.get(page.id)
        proj = Project.query.get(project_id)

        fs = FileService(app.config['UPLOAD_FOLDER'])
        image_path, style_text = resolve_page_template(page, proj, fs)

        assert image_path is None
        assert style_text == 'just words'


def test_resolve_priority_3_project_image_fallback(client, stub_submit_task, app):
    """Page has nothing, project.template_image_path used."""
    import os
    from services.task_manager import resolve_page_template
    from services.file_service import FileService
    from models import db, Project, Page

    project_id = _make_project(client)

    with app.app_context():
        proj = Project.query.get(project_id)
        # Place a real file at the legacy path so get_template_path resolves it
        legacy_rel = f'projects/{project_id}/template.png'
        legacy_abs = os.path.join(app.config['UPLOAD_FOLDER'], legacy_rel)
        os.makedirs(os.path.dirname(legacy_abs), exist_ok=True)
        with open(legacy_abs, 'wb') as f:
            f.write(_png_bytes().getvalue())
        proj.template_image_path = legacy_rel
        proj.template_style = 'legacy style'
        page = Page(id=str(uuid.uuid4()), project_id=project_id, order_index=0)
        db.session.add(page)
        db.session.commit()
        page = Page.query.get(page.id)
        proj = Project.query.get(project_id)

        fs = FileService(app.config['UPLOAD_FOLDER'])
        image_path, style_text = resolve_page_template(page, proj, fs)

        assert image_path is not None  # built from project legacy path
        assert style_text == 'legacy style'


def test_resolve_no_template_at_all(client, stub_submit_task, app):
    """Both page and project empty → (None, None)."""
    from services.task_manager import resolve_page_template
    from services.file_service import FileService
    from models import db, Project, Page

    project_id = _make_project(client)

    with app.app_context():
        page = Page(id=str(uuid.uuid4()), project_id=project_id, order_index=0)
        db.session.add(page)
        db.session.commit()
        page = Page.query.get(page.id)
        proj = Project.query.get(project_id)

        fs = FileService(app.config['UPLOAD_FOLDER'])
        image_path, style_text = resolve_page_template(page, proj, fs)

        assert image_path is None
        assert style_text is None


def test_single_page_generation_accepts_bound_multi_template(
        client, stub_submit_task, monkeypatch):
    """A page-level asset must satisfy the single-page generation guard."""
    from controllers import page_controller

    project_id = _make_project(client)
    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'Bound page', 'points': []},
            'description_content': {'text': 'Generate this page'},
        },
    )
    page_id = page_resp.get_json()['data']['page_id']
    asset_id = _upload_asset(client, project_id)

    mode_resp = client.patch(
        f'/api/projects/{project_id}/template-mode', json={'mode': 'multi'})
    assert mode_resp.status_code == 200
    bind_resp = client.patch(
        f'/api/projects/{project_id}/pages/{page_id}/template',
        json={
            'template_asset_id': asset_id,
            'selection_source': 'auto',
        },
    )
    assert bind_resp.status_code == 200

    class StubAI:
        @staticmethod
        def extract_image_urls_from_markdown(_text):
            return []

    monkeypatch.setattr(page_controller, 'get_ai_service', StubAI)
    response = client.post(
        f'/api/projects/{project_id}/pages/{page_id}/generate/image',
        json={'force_regenerate': True},
    )

    assert response.status_code == 202, response.get_json()
    assert response.get_json()['data']['page_id'] == page_id
    assert stub_submit_task[-1]['func'] == 'generate_single_page_image_task'


def test_single_page_generation_rejects_disabled_image_only_template(
        client, stub_submit_task, monkeypatch):
    """use_template=false must not accept a page-level image by itself."""
    from controllers import page_controller

    project_id = _make_project(client)
    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'Bound page', 'points': []},
            'description_content': {'text': 'Generate this page'},
        },
    )
    page_id = page_resp.get_json()['data']['page_id']
    asset_id = _upload_asset(client, project_id)
    client.patch(
        f'/api/projects/{project_id}/pages/{page_id}/template',
        json={'template_asset_id': asset_id, 'selection_source': 'auto'},
    )

    class StubAI:
        @staticmethod
        def extract_image_urls_from_markdown(_text):
            return []

    monkeypatch.setattr(page_controller, 'get_ai_service', StubAI)
    submitted_before = len(stub_submit_task)
    response = client.post(
        f'/api/projects/{project_id}/pages/{page_id}/generate/image',
        json={'force_regenerate': True, 'use_template': False},
    )

    assert response.status_code == 400
    assert response.get_json()['error']['message'] == (
        'No template image or style description found for page')
    assert len(stub_submit_task) == submitted_before


def test_single_page_generation_rejects_missing_bound_template_file(
        client, stub_submit_task, monkeypatch, app):
    """A stale page-level asset path must fail before task submission."""
    from controllers import page_controller
    from models import db, ProjectTemplateAsset

    project_id = _make_project(client)
    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'Bound page', 'points': []},
            'description_content': {'text': 'Generate this page'},
        },
    )
    page_id = page_resp.get_json()['data']['page_id']
    asset_id = _upload_asset(client, project_id)
    client.patch(
        f'/api/projects/{project_id}/pages/{page_id}/template',
        json={'template_asset_id': asset_id, 'selection_source': 'auto'},
    )
    with app.app_context():
        asset = ProjectTemplateAsset.query.get(asset_id)
        asset.image_path = 'missing/template.png'
        db.session.commit()

    class StubAI:
        @staticmethod
        def extract_image_urls_from_markdown(_text):
            return []

    monkeypatch.setattr(page_controller, 'get_ai_service', StubAI)
    submitted_before = len(stub_submit_task)
    response = client.post(
        f'/api/projects/{project_id}/pages/{page_id}/generate/image',
        json={'force_regenerate': True},
    )

    assert response.status_code == 400
    assert len(stub_submit_task) == submitted_before


def test_single_page_task_fails_if_template_disappears_after_submission(
        client, stub_submit_task, app):
    """The worker must not call image AI after its bound file disappears."""
    from models import db, Page, ProjectTemplateAsset, Task
    from services.file_service import FileService
    from services.task_manager import generate_single_page_image_task

    project_id = _make_project(client)
    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'Bound page', 'points': []},
            'description_content': {'text': 'Generate this page'},
        },
    )
    page_id = page_resp.get_json()['data']['page_id']
    asset_id = _upload_asset(client, project_id)
    client.patch(
        f'/api/projects/{project_id}/pages/{page_id}/template',
        json={'template_asset_id': asset_id, 'selection_source': 'auto'},
    )
    with app.app_context():
        asset = ProjectTemplateAsset.query.get(asset_id)
        asset.image_path = 'missing/template.png'
        task = Task(
            project_id=project_id,
            task_type='GENERATE_PAGE_IMAGE',
            status='PENDING',
        )
        db.session.add(task)
        db.session.commit()
        task_id = task.id

    class StubAI:
        @staticmethod
        def extract_image_urls_from_markdown(_text):
            return []

        @staticmethod
        def generate_image_prompt(*_args, **_kwargs):
            pytest.fail('image prompt generation should not be reached')

    generate_single_page_image_task(
        task_id,
        project_id,
        page_id,
        StubAI(),
        FileService(app.config['UPLOAD_FOLDER']),
        [],
        app=app,
    )

    with app.app_context():
        task = Task.query.get(task_id)
        page = Page.query.get(page_id)
        assert task.status == 'FAILED'
        assert task.error_message == (
            'No template image or style description found for page')
        assert page.status == 'FAILED'


def test_image_prompt_includes_page_style_block(client, stub_submit_task, app):
    """generate_image_prompt threads page_style_text into the prompt body."""
    from services.ai_service import AIService

    class FakeAI(AIService):
        def __init__(self):
            pass

        def generate_outline_text(self, outline):
            return 'fake outline'

        def remove_markdown_images(self, t):
            return t

    svc = FakeAI()
    prompt_with = svc.generate_image_prompt(
        outline=[], page={'title': 'p1'}, page_desc='hello world',
        page_index=2, has_template=True, page_style_text='retro 80s neon')
    assert 'retro 80s neon' in prompt_with
    assert '<page_style>' in prompt_with

    prompt_without = svc.generate_image_prompt(
        outline=[], page={'title': 'p1'}, page_desc='hello world',
        page_index=2, has_template=True)
    assert '<page_style>' not in prompt_without


def _style_only_project(client, app) -> str:
    from models import db, Project

    project_id = _make_project(client)
    with app.app_context():
        proj = Project.query.get(project_id)
        proj.template_style = 'style only fallback'
        db.session.commit()
    return project_id


def _material_probe_ai():
    from services.ai_service import AIService

    class ProbeAI(AIService):
        def __init__(self):
            super().__init__(
                text_provider=object(),
                image_provider=object(),
                caption_provider=object(),
            )

    return ProbeAI()


def test_single_page_precheck_reads_materials_from_extra_fields(
        client, stub_submit_task, monkeypatch, app, tmp_path):
    """Broken text refs must not reject when 配图与素材 has a loadable file."""
    from controllers import page_controller

    project_id = _style_only_project(client, app)
    upload_dir = tmp_path / 'uploads'
    material = upload_dir / 'materials' / 'ok.png'
    material.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (4, 4), color=(10, 20, 30)).save(material)
    monkeypatch.setitem(app.config, 'UPLOAD_FOLDER', str(upload_dir))
    monkeypatch.setenv('UPLOAD_FOLDER', str(upload_dir))

    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'material page', 'points': []},
            'description_content': {
                'text': 'copy only ![broken](/files/materials/missing.png)',
                'extra_fields': {
                    '配图与素材': '![logo](/files/materials/ok.png)',
                },
            },
        },
    )
    page_id = page_resp.get_json()['data']['page_id']

    monkeypatch.setattr(page_controller, 'get_ai_service', _material_probe_ai)
    submitted_before = len(stub_submit_task)
    response = client.post(
        f'/api/projects/{project_id}/pages/{page_id}/generate/image',
        json={'force_regenerate': True, 'use_template': False},
    )

    assert response.status_code == 202, response.get_json()
    assert len(stub_submit_task) == submitted_before + 1


def test_single_page_precheck_rejects_unloadable_extra_field_materials(
        client, stub_submit_task, monkeypatch, app):
    """All-failed materials in 配图与素材 must 400 before task submission."""
    from controllers import page_controller

    project_id = _style_only_project(client, app)
    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'material page', 'points': []},
            'description_content': {
                'text': 'page copy without images',
                'extra_fields': {
                    '配图与素材': '![gone](/files/materials/missing.png)',
                },
            },
        },
    )
    page_id = page_resp.get_json()['data']['page_id']

    monkeypatch.setattr(page_controller, 'get_ai_service', _material_probe_ai)
    submitted_before = len(stub_submit_task)
    response = client.post(
        f'/api/projects/{project_id}/pages/{page_id}/generate/image',
        json={'force_regenerate': True, 'use_template': False},
    )

    assert response.status_code == 400
    assert 'material could not be loaded: /files/materials/missing.png' in (
        response.get_json()['error']['message']
    )
    assert len(stub_submit_task) == submitted_before


def test_single_page_task_fails_when_extra_field_materials_unloadable(
        client, stub_submit_task, app):
    """Worker must fail the page when 配图与素材 refs cannot be loaded."""
    from models import db, Page, Task
    from services.file_service import FileService
    from services.task_manager import generate_single_page_image_task

    project_id = _style_only_project(client, app)
    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'material page', 'points': []},
            'description_content': {
                'text': 'page copy',
                'extra_fields': {
                    '配图与素材': '![gone](/files/materials/missing.png)',
                },
            },
        },
    )
    page_id = page_resp.get_json()['data']['page_id']
    with app.app_context():
        task = Task(
            project_id=project_id,
            task_type='GENERATE_PAGE_IMAGE',
            status='PENDING',
        )
        db.session.add(task)
        db.session.commit()
        task_id = task.id

    generate_single_page_image_task(
        task_id,
        project_id,
        page_id,
        _material_probe_ai(),
        FileService(app.config['UPLOAD_FOLDER']),
        [],
        use_template=False,
        app=app,
    )

    with app.app_context():
        task = Task.query.get(task_id)
        page = Page.query.get(page_id)
        assert task.status == 'FAILED'
        assert 'material could not be loaded: /files/materials/missing.png' in (
            task.error_message or ''
        )
        assert page.status == 'FAILED'


def test_batch_images_task_fails_when_extra_field_materials_unloadable(
        client, stub_submit_task, app):
    """Batch worker must fail the page and expose named material errors on the task."""
    from models import db, Page, Task
    from services.file_service import FileService
    from services.task_manager import generate_images_task

    project_id = _style_only_project(client, app)
    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'material page', 'points': []},
            'description_content': {
                'text': 'page copy',
                'extra_fields': {
                    '配图与素材': '![gone](/files/materials/missing.png)',
                },
            },
        },
    )
    page_id = page_resp.get_json()['data']['page_id']
    with app.app_context():
        task = Task(
            project_id=project_id,
            task_type='GENERATE_IMAGES',
            status='PENDING',
        )
        task.set_progress({'total': 1, 'completed': 0, 'failed': 0})
        db.session.add(task)
        db.session.commit()
        task_id = task.id

    generate_images_task(
        task_id,
        project_id,
        _material_probe_ai(),
        FileService(app.config['UPLOAD_FOLDER']),
        [{'title': 'material page', 'points': []}],
        use_template=False,
        max_workers=1,
        app=app,
        page_ids=[page_id],
    )

    with app.app_context():
        task = Task.query.get(task_id)
        page = Page.query.get(page_id)
        progress = task.get_progress()
        payload = task.to_dict()
        expected = 'material could not be loaded: /files/materials/missing.png'
        assert page.status == 'FAILED'
        assert task.status == 'FAILED'
        assert expected in (task.error_message or '')
        assert expected in (payload.get('error_message') or '')
        assert progress.get('failed') == 1
        assert any(
            expected in str(entry.get('error') or '')
            and entry.get('page_id') == page_id
            for entry in (progress.get('page_errors') or [])
        )
        assert any(
            expected in str(entry.get('error') or '')
            for entry in ((payload.get('progress') or {}).get('page_errors') or [])
        )


def test_batch_images_task_surfaces_material_errors_on_partial_success(
        client, stub_submit_task, app, monkeypatch):
    """Mixed batch must keep successful pages while exposing named material failures."""
    from models import db, Page, Task
    from services import task_manager as tm
    from services.file_service import FileService
    from services.task_manager import generate_images_task

    project_id = _style_only_project(client, app)
    bad_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'bad materials', 'points': []},
            'description_content': {
                'text': 'bad page',
                'extra_fields': {
                    '配图与素材': '![gone](/files/materials/missing.png)',
                },
            },
        },
    )
    good_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 1,
            'outline_content': {'title': 'plain page', 'points': []},
            'description_content': {'text': 'no material refs'},
        },
    )
    bad_page_id = bad_resp.get_json()['data']['page_id']
    good_page_id = good_resp.get_json()['data']['page_id']

    def fake_generate_image_until_quality_passes(generate_fn, *args, **kwargs):
        return Image.new('RGB', (8, 8), color=(1, 2, 3))

    def fake_save_image_with_version(
            _image, _project_id, page_id, _file_service, page_obj=None, image_format='PNG'):
        if page_obj is not None:
            page_obj.generated_image_path = f'generated/{page_id}.png'
            page_obj.status = 'COMPLETED'
            db.session.commit()
        return (f'generated/{page_id}.png', 1)

    monkeypatch.setattr(
        tm, 'generate_image_until_quality_passes', fake_generate_image_until_quality_passes
    )
    monkeypatch.setattr(tm, 'save_image_with_version', fake_save_image_with_version)

    with app.app_context():
        task = Task(
            project_id=project_id,
            task_type='GENERATE_IMAGES',
            status='PENDING',
        )
        task.set_progress({'total': 2, 'completed': 0, 'failed': 0})
        db.session.add(task)
        db.session.commit()
        task_id = task.id

    generate_images_task(
        task_id,
        project_id,
        _material_probe_ai(),
        FileService(app.config['UPLOAD_FOLDER']),
        [
            {'title': 'bad materials', 'points': []},
            {'title': 'plain page', 'points': []},
        ],
        use_template=False,
        max_workers=2,
        app=app,
        page_ids=[bad_page_id, good_page_id],
    )

    with app.app_context():
        task = Task.query.get(task_id)
        bad_page = Page.query.get(bad_page_id)
        good_page = Page.query.get(good_page_id)
        progress = task.get_progress()
        payload = task.to_dict()
        expected = 'material could not be loaded: /files/materials/missing.png'

        assert bad_page.status == 'FAILED'
        assert good_page.status == 'COMPLETED'
        assert task.status == 'COMPLETED'
        assert progress.get('completed') == 1
        assert progress.get('failed') == 1
        assert expected in (task.error_message or '')
        assert expected in (payload.get('error_message') or '')
        assert expected in (progress.get('warning_message') or '')
        assert expected in ((payload.get('progress') or {}).get('warning_message') or '')
        assert any(
            expected in str(entry.get('error') or '')
            and entry.get('page_id') == bad_page_id
            for entry in (progress.get('page_errors') or [])
        )


def _page_ready_for_edit(client, app, project_id: str) -> str:
    """Create a page that already has a generated image (edit API prerequisite)."""
    import os
    from models import db, Page

    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'edit page', 'points': []},
            'description_content': {'text': 'edit me'},
        },
    )
    page_id = page_resp.get_json()['data']['page_id']
    with app.app_context():
        page = Page.query.get(page_id)
        rel = f'projects/{project_id}/pages/{page_id}.png'
        abs_path = os.path.join(app.config['UPLOAD_FOLDER'], rel)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        Image.new('RGB', (8, 8), color=(1, 2, 3)).save(abs_path)
        page.generated_image_path = rel
        page.status = 'COMPLETED'
        db.session.commit()
    return page_id


def test_edit_page_precheck_rejects_unloadable_materials_even_with_template(
        client, stub_submit_task, monkeypatch, app):
    """#703: loadable template must not mask all-failed desc_image_urls on edit."""
    import os
    from controllers import page_controller
    from models import db, Project

    project_id = _style_only_project(client, app)
    page_id = _page_ready_for_edit(client, app, project_id)

    with app.app_context():
        proj = Project.query.get(project_id)
        legacy_rel = f'projects/{project_id}/template.png'
        legacy_abs = os.path.join(app.config['UPLOAD_FOLDER'], legacy_rel)
        os.makedirs(os.path.dirname(legacy_abs), exist_ok=True)
        Image.new('RGB', (8, 8), color=(9, 9, 9)).save(legacy_abs)
        proj.template_image_path = legacy_rel
        db.session.commit()

    monkeypatch.setattr(page_controller, 'get_ai_service', _material_probe_ai)
    submitted_before = len(stub_submit_task)
    response = client.post(
        f'/api/projects/{project_id}/pages/{page_id}/edit/image',
        json={
            'edit_instruction': 'make it brighter',
            'context_images': {
                'use_template': True,
                'desc_image_urls': ['/files/materials/missing.png'],
            },
        },
    )

    assert response.status_code == 400
    assert 'material could not be loaded: /files/materials/missing.png' in (
        response.get_json()['error']['message']
    )
    assert len(stub_submit_task) == submitted_before


def test_edit_page_multipart_precheck_reads_flat_desc_image_urls(
        client, stub_submit_task, monkeypatch, app):
    """multipart must use flat use_template/desc_image_urls, not empty context_images dict."""
    import json
    import os
    from controllers import page_controller
    from models import db, Project

    project_id = _style_only_project(client, app)
    page_id = _page_ready_for_edit(client, app, project_id)

    with app.app_context():
        proj = Project.query.get(project_id)
        legacy_rel = f'projects/{project_id}/template.png'
        legacy_abs = os.path.join(app.config['UPLOAD_FOLDER'], legacy_rel)
        os.makedirs(os.path.dirname(legacy_abs), exist_ok=True)
        Image.new('RGB', (8, 8), color=(9, 9, 9)).save(legacy_abs)
        proj.template_image_path = legacy_rel
        db.session.commit()

    monkeypatch.setattr(page_controller, 'get_ai_service', _material_probe_ai)
    submitted_before = len(stub_submit_task)
    response = client.post(
        f'/api/projects/{project_id}/pages/{page_id}/edit/image',
        data={
            'edit_instruction': 'make it brighter',
            'use_template': 'true',
            'desc_image_urls': json.dumps(['/files/materials/missing.png']),
        },
        content_type='multipart/form-data',
    )

    assert response.status_code == 400
    assert 'material could not be loaded: /files/materials/missing.png' in (
        response.get_json()['error']['message']
    )
    assert len(stub_submit_task) == submitted_before


def test_edit_page_image_task_fails_when_materials_unloadable_with_template(
        client, stub_submit_task, app, tmp_path):
    """Worker must hard-fail materials independently of a loadable template."""
    import os
    from models import db, Page, Task
    from services.file_service import FileService
    from services.task_manager import edit_page_image_task

    project_id = _style_only_project(client, app)
    page_id = _page_ready_for_edit(client, app, project_id)

    template_path = tmp_path / 'template.png'
    Image.new('RGB', (8, 8), color=(4, 5, 6)).save(template_path)

    with app.app_context():
        task = Task(
            project_id=project_id,
            task_type='EDIT_PAGE_IMAGE',
            status='PENDING',
        )
        db.session.add(task)
        db.session.commit()
        task_id = task.id

    edit_page_image_task(
        task_id,
        project_id,
        page_id,
        'make it brighter',
        _material_probe_ai(),
        FileService(app.config['UPLOAD_FOLDER']),
        template_image_path=str(template_path),
        material_ref_images=['/files/materials/missing.png'],
        app=app,
    )

    with app.app_context():
        task = Task.query.get(task_id)
        page = Page.query.get(page_id)
        expected = 'material could not be loaded: /files/materials/missing.png'
        assert task.status == 'FAILED'
        assert expected in (task.error_message or '')
        assert page.status == 'FAILED'
        # Prior generated image must remain (edit did not falsely succeed).
        assert page.generated_image_path
        assert os.path.isfile(
            os.path.join(app.config['UPLOAD_FOLDER'], page.generated_image_path)
        )


def test_edit_page_precheck_defers_remote_materials_without_download(
        client, stub_submit_task, monkeypatch, app):
    """Remote refs must not be downloaded on edit precheck (worker revalidates)."""
    from controllers import page_controller
    from services.ai_service import AIService

    project_id = _style_only_project(client, app)
    page_id = _page_ready_for_edit(client, app, project_id)

    download_calls = []

    def boom(url):
        download_calls.append(url)
        raise AssertionError(f'edit precheck must not download: {url}')

    monkeypatch.setattr(page_controller, 'get_ai_service', _material_probe_ai)
    monkeypatch.setattr(AIService, 'download_image_from_url', staticmethod(boom))

    submitted_before = len(stub_submit_task)
    response = client.post(
        f'/api/projects/{project_id}/pages/{page_id}/edit/image',
        json={
            'edit_instruction': 'make it brighter',
            'context_images': {
                'use_template': False,
                'desc_image_urls': [
                    'https://slow.example/a.png',
                    'https://slow.example/b.png',
                    'https://slow.example/c.png',
                    '/files/materials/missing.png',
                ],
            },
        },
    )

    assert response.status_code == 202, response.get_json()
    assert 'task_id' in response.get_json()['data']
    assert len(stub_submit_task) == submitted_before + 1
    assert download_calls == []
    # Deferred remotes remain in the material list handed to the worker.
    # submit_task(task_id, func, project_id, page_id, instruction, ai, files,
    #             aspect, resolution, original_description, template, materials, ...)
    material_refs = stub_submit_task[-1]['args'][9]
    assert material_refs == [
        'https://slow.example/a.png',
        'https://slow.example/b.png',
        'https://slow.example/c.png',
    ]


def test_single_page_precheck_defers_remote_materials_without_download(
        client, stub_submit_task, monkeypatch, app):
    """Single-page generate precheck must defer http(s) refs to the worker."""
    from controllers import page_controller
    from services.ai_service import AIService

    project_id = _style_only_project(client, app)
    page_resp = client.post(
        f'/api/projects/{project_id}/pages',
        json={
            'order_index': 0,
            'outline_content': {'title': 'remote materials', 'points': []},
            'description_content': {
                'text': 'page copy',
                'extra_fields': {
                    '配图与素材': (
                        '![a](https://slow.example/a.png) '
                        '![b](https://slow.example/b.png) '
                        '![gone](/files/materials/missing.png)'
                    ),
                },
            },
        },
    )
    page_id = page_resp.get_json()['data']['page_id']

    download_calls = []

    def boom(url):
        download_calls.append(url)
        raise AssertionError(f'single-page precheck must not download: {url}')

    monkeypatch.setattr(page_controller, 'get_ai_service', _material_probe_ai)
    monkeypatch.setattr(AIService, 'download_image_from_url', staticmethod(boom))

    submitted_before = len(stub_submit_task)
    response = client.post(
        f'/api/projects/{project_id}/pages/{page_id}/generate/image',
        json={'force_regenerate': True, 'use_template': False},
    )

    assert response.status_code == 202, response.get_json()
    assert len(stub_submit_task) == submitted_before + 1
    assert download_calls == []
