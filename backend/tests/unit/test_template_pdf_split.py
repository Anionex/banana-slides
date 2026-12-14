"""Unit tests for SPLIT_TEMPLATE_PDF worker semantics (re-split / skip-existing)."""
import os
import time
import uuid
from pathlib import Path

import fitz
from PIL import Image


def _make_pdf(path: Path, page_count: int = 3) -> None:
    doc = fitz.open()
    for i in range(page_count):
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 80), f'Page {i + 1}', fontsize=24)
    doc.save(str(path))
    doc.close()


def _png_bytes(color=(0, 128, 255)):
    import io
    img = Image.new('RGB', (40, 30), color=color)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def _seed_project(client) -> str:
    resp = client.post('/api/projects', json={
        'creation_type': 'idea',
        'idea_prompt': 'pdf split test',
    })
    assert resp.status_code in (200, 201)
    return resp.get_json()['data']['project_id']


def test_split_skips_existing_pages_and_keeps_source_pdf_id(client, monkeypatch, tmp_path):
    from flask import current_app
    from models import Task, ProjectTemplateAsset, db
    from services.file_service import FileService
    from services.task_manager import process_template_pdf_split_task

    project_id = _seed_project(client)
    source_pdf_id = str(uuid.uuid4())
    job_task_id = str(uuid.uuid4())

    file_service = FileService(current_app.config['UPLOAD_FOLDER'])
    pdf_abs = Path(file_service.upload_folder) / project_id / 'template-pdf' / f'{source_pdf_id}.pdf'
    pdf_abs.parent.mkdir(parents=True, exist_ok=True)
    _make_pdf(pdf_abs, page_count=3)
    old = time.time() - 2 * 86400
    os.utime(pdf_abs, (old, old))
    pdf_relpath = pdf_abs.relative_to(file_service.upload_folder).as_posix()

    # Page 2 already imported from a prior split of the same PDF.
    existing_id = str(uuid.uuid4())
    seed = tmp_path / 'seed.png'
    seed.write_bytes(_png_bytes())
    existing_path, existing_thumb = file_service.save_template_asset_from_path(
        str(seed), project_id, existing_id
    )
    db.session.add(ProjectTemplateAsset(
        id=existing_id,
        project_id=project_id,
        image_path=existing_path,
        thumb_path=existing_thumb,
        source='pdf_split',
        source_pdf_id=source_pdf_id,
        source_page_index=2,
        analysis_status='completed',
        sort_order=0,
    ))

    task = Task(
        id=job_task_id,
        project_id=project_id,
        task_type='SPLIT_TEMPLATE_PDF',
        status='PENDING',
    )
    task.set_progress({
        'total': 0,
        'completed': 0,
        'failed': 0,
        'skipped': 0,
        'created_asset_ids': [],
        'source_pdf_id': source_pdf_id,
    })
    db.session.add(task)
    db.session.commit()

    submitted = []

    def _record(task_id, func, *args, **kwargs):
        submitted.append({'task_id': task_id, 'func': func.__name__})

    from services import task_manager as tm
    monkeypatch.setattr(tm.task_manager, 'submit_task', _record)

    process_template_pdf_split_task(
        job_task_id,
        project_id,
        pdf_relpath,
        file_service,
        current_app._get_current_object(),
        source_pdf_id=source_pdf_id,
        skip_existing_pages=True,
    )

    refreshed = Task.query.get(job_task_id)
    assert refreshed.status == 'COMPLETED'
    progress = refreshed.get_progress()
    assert progress['total'] == 3
    assert progress['skipped'] == 1
    assert progress['completed'] == 2
    assert progress['failed'] == 0
    assert progress['source_pdf_id'] == source_pdf_id
    assert len(progress['created_asset_ids']) == 2

    assets = (
        ProjectTemplateAsset.query
        .filter_by(project_id=project_id, source_pdf_id=source_pdf_id)
        .order_by(ProjectTemplateAsset.source_page_index.asc())
        .all()
    )
    assert [a.source_page_index for a in assets] == [1, 2, 3]
    assert all(a.source_pdf_id == source_pdf_id for a in assets)
    # Existing page-2 row must not have been replaced.
    assert ProjectTemplateAsset.query.get(existing_id) is not None
    # Analyze enqueued only for newly created pages.
    assert len(submitted) == 2
    assert pdf_abs.stat().st_mtime > old

    # A second retry with every page present is a no-op, including AI analysis.
    retry = Task(project_id=project_id, task_type='SPLIT_TEMPLATE_PDF', status='PENDING')
    db.session.add(retry)
    db.session.commit()
    retry_id = retry.id
    process_template_pdf_split_task(
        retry_id, project_id, pdf_relpath, file_service, current_app._get_current_object(),
        source_pdf_id=source_pdf_id, skip_existing_pages=True,
    )
    db.session.refresh(retry)
    assert retry.status == 'COMPLETED'
    assert retry.get_progress()['skipped'] == 3
    assert retry.get_progress()['created_asset_ids'] == []
    assert len(submitted) == 2
