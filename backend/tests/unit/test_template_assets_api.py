"""Integration tests for the per-page template Asset CRUD endpoints.

The async tasks (analyze / auto-match / split) are stubbed at the
`task_manager.submit_task` boundary so tests can assert immediate API
behaviour without waiting on the ThreadPoolExecutor.
"""
import io
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image


@pytest.fixture
def stub_submit_task(monkeypatch):
    """Replace task_manager.submit_task with a recorder no-op."""
    calls = []

    def _record(task_id, func, *args, **kwargs):
        calls.append({'task_id': task_id, 'func': func.__name__,
                      'args': args, 'kwargs': kwargs})

    from services import task_manager as tm
    monkeypatch.setattr(tm.task_manager, 'submit_task', _record)
    return calls


def _png_bytes(color=(0, 128, 255)):
    img = Image.new('RGB', (40, 30), color=color)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return buf


def _make_project(client) -> str:
    resp = client.post('/api/projects', json={
        'creation_type': 'idea',
        'idea_prompt': 'asset CRUD test',
    })
    assert resp.status_code in (200, 201)
    return resp.get_json()['data']['project_id']


def _make_page(client, project_id: str, order_index: int = 0) -> str:
    """Insert a page directly via the ORM (creating projects via API only seeds 1)."""
    from models import db, Page
    page = Page(id=str(uuid.uuid4()), project_id=project_id, order_index=order_index)
    db.session.add(page)
    db.session.commit()
    return page.id


def test_upload_template_asset_creates_record_and_enqueues_analyze(
        client, stub_submit_task):
    project_id = _make_project(client)

    resp = client.post(
        f'/api/projects/{project_id}/template-assets',
        data={'image': (_png_bytes(), 'cover.png'), 'user_label': '封面'},
        content_type='multipart/form-data',
    )
    assert resp.status_code == 201
    payload = resp.get_json()['data']
    assert payload['asset']['user_label'] == '封面'
    assert payload['asset']['source'] == 'upload'
    assert payload['asset']['analysis_status'] == 'pending'
    assert payload['analyze_task_id']

    assert any(c['func'] == 'analyze_template_task' for c in stub_submit_task)


def test_upload_template_asset_marks_task_failed_when_submit_fails(client, monkeypatch):
    from models import Task
    from services import task_manager as tm

    def _fail_submit(*args, **kwargs):
        raise RuntimeError('queue full')

    monkeypatch.setattr(tm.task_manager, 'submit_task', _fail_submit)
    project_id = _make_project(client)

    with pytest.raises(RuntimeError, match='queue full'):
        client.post(
            f'/api/projects/{project_id}/template-assets',
            data={'image': (_png_bytes(), 'cover.png')},
            content_type='multipart/form-data',
        )

    task = Task.query.filter_by(project_id=project_id, task_type='ANALYZE_TEMPLATE').one()
    assert task.status == 'FAILED'
    assert 'Task submission failed: queue full' in task.error_message
    assert task.completed_at is not None


def test_upload_template_pdf_marks_task_failed_when_submit_fails(client, monkeypatch):
    from models import Task
    from services import task_manager as tm

    def _fail_submit(*args, **kwargs):
        raise RuntimeError('executor stopped')

    monkeypatch.setattr(tm.task_manager, 'submit_task', _fail_submit)
    project_id = _make_project(client)

    with pytest.raises(RuntimeError, match='executor stopped'):
        client.post(
            f'/api/projects/{project_id}/template-assets/upload-pdf',
            data={'pdf': (io.BytesIO(b'%PDF-1.4\n%%EOF\n'), 'template.pdf')},
            content_type='multipart/form-data',
        )

    task = Task.query.filter_by(project_id=project_id, task_type='SPLIT_TEMPLATE_PDF').one()
    assert task.status == 'FAILED'
    assert 'Task submission failed: executor stopped' in task.error_message
    assert task.completed_at is not None


def test_upload_with_bind_to_page_links_page(client, stub_submit_task):
    from models import db, Page

    project_id = _make_project(client)
    page_id = _make_page(client, project_id)
    page = Page.query.get(page_id)
    page.template_match_reason = 'old auto match'
    page.template_match_confidence = 0.77
    db.session.commit()

    resp = client.post(
        f'/api/projects/{project_id}/template-assets?bind_to_page={page_id}',
        data={'image': (_png_bytes(), 'a.png')},
        content_type='multipart/form-data',
    )
    assert resp.status_code == 201
    asset_id = resp.get_json()['data']['asset']['id']

    page = Page.query.get(page_id)
    assert page.template_asset_id == asset_id
    assert page.template_selection_source == 'manual'
    assert page.template_match_reason is None
    assert page.template_match_confidence is None


def test_upload_with_bad_bind_to_page_returns_400(client, stub_submit_task):
    project_id = _make_project(client)
    resp = client.post(
        f'/api/projects/{project_id}/template-assets?bind_to_page=does-not-exist',
        data={'image': (_png_bytes(), 'a.png')},
        content_type='multipart/form-data',
    )
    assert resp.status_code == 400


def test_list_template_assets_orders_by_sort_order(client, stub_submit_task):
    project_id = _make_project(client)
    for i in range(3):
        client.post(
            f'/api/projects/{project_id}/template-assets',
            data={'image': (_png_bytes(color=(10 * i, 0, 0)), f'a{i}.png')},
            content_type='multipart/form-data',
        )

    resp = client.get(f'/api/projects/{project_id}/template-assets')
    assert resp.status_code == 200
    assets = resp.get_json()['data']['assets']
    assert len(assets) == 3
    sort_orders = [a['sort_order'] for a in assets]
    assert sort_orders == sorted(sort_orders)


def test_patch_template_asset_updates_label_and_marks_user_edited(
        client, stub_submit_task):
    project_id = _make_project(client)
    asset_id = client.post(
        f'/api/projects/{project_id}/template-assets',
        data={'image': (_png_bytes(), 'a.png')},
        content_type='multipart/form-data',
    ).get_json()['data']['asset']['id']

    resp = client.patch(
        f'/api/projects/{project_id}/template-assets/{asset_id}',
        json={'user_label': '对比页', 'analysis_json': {'summary': 'hi'},
              'analysis_notes': 'manually adjusted'},
    )
    assert resp.status_code == 200
    asset = resp.get_json()['data']['asset']
    assert asset['user_label'] == '对比页'
    assert asset['analysis_json'] == {'summary': 'hi'}
    assert asset['analysis_notes'] == 'manually adjusted'

    from models import ProjectTemplateAsset
    refreshed = ProjectTemplateAsset.query.get(asset_id)
    assert refreshed.user_edited_analysis is True


def test_patch_template_asset_rejects_status(client, stub_submit_task):
    project_id = _make_project(client)
    asset_id = client.post(
        f'/api/projects/{project_id}/template-assets',
        data={'image': (_png_bytes(), 'a.png')},
        content_type='multipart/form-data',
    ).get_json()['data']['asset']['id']

    resp = client.patch(
        f'/api/projects/{project_id}/template-assets/{asset_id}',
        json={'analysis_status': 'completed'},
    )
    assert resp.status_code == 400


def test_delete_asset_clears_referenced_pages(client, stub_submit_task):
    from models import db, Page

    project_id = _make_project(client)
    page1 = _make_page(client, project_id, order_index=0)
    page2 = _make_page(client, project_id, order_index=1)

    asset_id = client.post(
        f'/api/projects/{project_id}/template-assets',
        data={'image': (_png_bytes(), 'a.png')},
        content_type='multipart/form-data',
    ).get_json()['data']['asset']['id']

    Page.query.filter(Page.id.in_([page1, page2])).update(
        {Page.template_asset_id: asset_id,
         Page.template_selection_source: 'manual',
         Page.template_match_reason: 'stale match',
         Page.template_match_confidence: 0.83},
        synchronize_session=False,
    )
    db.session.commit()

    db.session.execute(db.text('PRAGMA foreign_keys = ON'))

    resp = client.delete(f'/api/projects/{project_id}/template-assets/{asset_id}')
    assert resp.status_code == 200
    body = resp.get_json()['data']
    assert body['deleted'] is True
    assert set(body['cleared_page_ids']) == {page1, page2}

    refreshed = {p.id: p for p in Page.query.filter(
        Page.id.in_([page1, page2])).all()}
    for p in refreshed.values():
        assert p.template_asset_id is None
        assert p.template_selection_source is None
        assert p.template_match_reason is None
        assert p.template_match_confidence is None


def test_reanalyze_resets_status(client, stub_submit_task):
    from models import ProjectTemplateAsset, db
    project_id = _make_project(client)
    asset_id = client.post(
        f'/api/projects/{project_id}/template-assets',
        data={'image': (_png_bytes(), 'a.png')},
        content_type='multipart/form-data',
    ).get_json()['data']['asset']['id']

    asset = ProjectTemplateAsset.query.get(asset_id)
    asset.analysis_status = 'failed'
    asset.analysis_error = 'previous failure'
    db.session.commit()

    resp = client.post(f'/api/projects/{project_id}/template-assets/{asset_id}/reanalyze')
    assert resp.status_code == 202

    refreshed = ProjectTemplateAsset.query.get(asset_id)
    assert refreshed.analysis_status == 'pending'
    assert refreshed.analysis_error is None


def _seed_retained_pdf(client, project_id: str, source_pdf_id: str):
    """Write a retained template PDF under the app upload folder."""
    from flask import current_app
    from pathlib import Path

    pdf_dir = Path(current_app.config['UPLOAD_FOLDER']) / project_id / 'template-pdf'
    pdf_dir.mkdir(parents=True, exist_ok=True)
    path = pdf_dir / f'{source_pdf_id}.pdf'
    path.write_bytes(b'%PDF-1.4\n%%EOF\n')
    return path


def test_expired_template_pdf_cannot_be_revived_between_sweeps(client, stub_submit_task, monkeypatch):
    from services import file_service

    project_id = _make_project(client)
    pdf_id = str(uuid.uuid4())
    path = _seed_retained_pdf(client, project_id, pdf_id)
    old = time.time() - 8 * 86400
    os.utime(path, (old, old))
    monkeypatch.setattr(file_service, '_last_template_pdf_cleanup_at', time.time())
    url = f'/api/projects/{project_id}/template-assets'
    assert client.get(url).get_json()['data']['retained_pdfs'] == []
    response = client.post(f'{url}/resplit-pdf', json={'source_pdf_id': pdf_id})
    assert response.status_code == 404
    assert response.get_json()['error']['code'] == 'TEMPLATE_PDF_NOT_FOUND'
    assert not stub_submit_task
    assert path.stat().st_mtime == pytest.approx(old, abs=0.01)


def test_failed_resplit_submission_does_not_renew_pdf(client, monkeypatch):
    from services import task_manager as tm

    project_id = _make_project(client)
    pdf_id = str(uuid.uuid4())
    path = _seed_retained_pdf(client, project_id, pdf_id)
    old = time.time() - 2 * 86400
    os.utime(path, (old, old))

    def fail_submit(*args, **kwargs):
        raise RuntimeError('executor stopped')

    monkeypatch.setattr(tm.task_manager, 'submit_task', fail_submit)
    with pytest.raises(RuntimeError, match='executor stopped'):
        client.post(f'/api/projects/{project_id}/template-assets/resplit-pdf',
                    json={'source_pdf_id': pdf_id})
    assert path.stat().st_mtime == pytest.approx(old, abs=0.01)


def test_resplit_matches_pdf_id_before_checking_active_task(client, stub_submit_task):
    project_id = _make_project(client)
    pdf_id = str(uuid.uuid4())
    _seed_retained_pdf(client, project_id, pdf_id)
    url = f'/api/projects/{project_id}/template-assets/resplit-pdf'
    assert client.post(url, json={'source_pdf_id': pdf_id}).status_code == 202
    assert client.post(url, json={'source_pdf_id': f' {pdf_id} '}).status_code == 409
    assert len(stub_submit_task) == 1


def test_sweep_keeps_pdf_for_admitted_resplit_until_terminal(client, app, stub_submit_task):
    from models import Task, db
    from services.file_service import FileService

    project_id = _make_project(client)
    pdf_id = str(uuid.uuid4())
    path = _seed_retained_pdf(client, project_id, pdf_id)
    response = client.post(f'/api/projects/{project_id}/template-assets/resplit-pdf',
                           json={'source_pdf_id': pdf_id})
    task = db.session.get(Task, response.get_json()['data']['task_id'])
    service = FileService(app.config['UPLOAD_FOLDER'])
    old = time.time() - 8 * 86400
    os.utime(path, (old, old))
    for status in ('PENDING', 'PROCESSING', 'FAILED'):
        task.status = status
        db.session.commit()
        service.cleanup_expired_template_pdfs()
        assert path.exists() == (status != 'FAILED')


def test_list_template_assets_includes_retained_pdfs(client, stub_submit_task):
    project_id = _make_project(client)
    source_pdf_id = str(uuid.uuid4())
    _seed_retained_pdf(client, project_id, source_pdf_id)

    resp = client.get(f'/api/projects/{project_id}/template-assets')
    assert resp.status_code == 200
    retained = resp.get_json()['data']['retained_pdfs']
    assert any(item['source_pdf_id'] == source_pdf_id for item in retained)


def test_resplit_template_pdf_enqueues_split(client, stub_submit_task):
    project_id = _make_project(client)
    source_pdf_id = str(uuid.uuid4())
    _seed_retained_pdf(client, project_id, source_pdf_id)

    resp = client.post(
        f'/api/projects/{project_id}/template-assets/resplit-pdf',
        json={'source_pdf_id': source_pdf_id},
    )
    assert resp.status_code == 202
    task_id = resp.get_json()['data']['task_id']
    assert task_id != source_pdf_id

    from models import Task
    task = Task.query.get(task_id)
    assert task.task_type == 'SPLIT_TEMPLATE_PDF'
    assert task.status == 'PENDING'
    assert task.get_progress()['source_pdf_id'] == source_pdf_id

    assert any(c['func'] == 'process_template_pdf_split_task' for c in stub_submit_task)
    call = next(c for c in stub_submit_task if c['func'] == 'process_template_pdf_split_task')
    assert call['kwargs']['source_pdf_id'] == source_pdf_id
    assert call['kwargs']['skip_existing_pages'] is True


def test_resplit_template_pdf_missing_returns_404(client, stub_submit_task):
    project_id = _make_project(client)
    resp = client.post(
        f'/api/projects/{project_id}/template-assets/resplit-pdf',
        json={'source_pdf_id': str(uuid.uuid4())},
    )
    assert resp.status_code == 404
    body = resp.get_json()
    assert body['success'] is False
    assert body['error']['code'] == 'TEMPLATE_PDF_NOT_FOUND'
    assert 're-upload' in body['error']['message'].lower()


def test_resplit_template_pdf_rejects_concurrent(client, stub_submit_task):
    from models import Task, db

    project_id = _make_project(client)
    source_pdf_id = str(uuid.uuid4())
    _seed_retained_pdf(client, project_id, source_pdf_id)

    active = Task(
        project_id=project_id,
        task_type='SPLIT_TEMPLATE_PDF',
        status='PROCESSING',
    )
    active.set_progress({
        'total': 3,
        'completed': 1,
        'failed': 0,
        'skipped': 0,
        'created_asset_ids': [],
        'source_pdf_id': source_pdf_id,
    })
    db.session.add(active)
    db.session.commit()

    resp = client.post(
        f'/api/projects/{project_id}/template-assets/resplit-pdf',
        json={'source_pdf_id': source_pdf_id},
    )
    assert resp.status_code == 409
    body = resp.get_json()
    assert body['error']['code'] == 'SPLIT_IN_PROGRESS'
    assert body['error']['task_id'] == active.id


def test_resplit_template_pdf_serializes_racing_requests(
    client, app, stub_submit_task
):
    """Two simultaneous resplits must yield one 202 and one SPLIT_IN_PROGRESS."""
    from models import Task, db

    project_id = _make_project(client)
    source_pdf_id = str(uuid.uuid4())
    _seed_retained_pdf(client, project_id, source_pdf_id)

    barrier = threading.Barrier(2)

    def race(_):
        with app.test_client() as requester:
            # Fail fast instead of hanging the suite if a worker dies pre-wait.
            barrier.wait(timeout=5)
            return requester.post(
                f'/api/projects/{project_id}/template-assets/resplit-pdf',
                json={'source_pdf_id': source_pdf_id},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(race, range(2)))

    statuses = sorted(resp.status_code for resp in responses)
    assert statuses == [202, 409], (
        f'expected one admit + one conflict, got {statuses}; '
        f'bodies={[r.get_json() for r in responses]}'
    )
    conflict = next(resp for resp in responses if resp.status_code == 409)
    assert conflict.get_json()['error']['code'] == 'SPLIT_IN_PROGRESS'

    db.session.expire_all()
    pending = (
        Task.query
        .filter_by(project_id=project_id, task_type='SPLIT_TEMPLATE_PDF')
        .filter(Task.status.in_(('PENDING', 'PROCESSING')))
        .all()
    )
    matching = [
        task for task in pending
        if (task.get_progress() or {}).get('source_pdf_id') == source_pdf_id
    ]
    assert len(matching) == 1


def test_resplit_template_pdf_requires_source_pdf_id(client, stub_submit_task):
    project_id = _make_project(client)
    resp = client.post(
        f'/api/projects/{project_id}/template-assets/resplit-pdf',
        json={},
    )
    assert resp.status_code == 400
