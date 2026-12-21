"""
项目管理API单元测试
"""

import pytest
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from conftest import assert_success_response, assert_error_response


class TestProjectCreate:
    """项目创建测试"""
    
    def test_create_project_idea_mode(self, client):
        """测试从想法创建项目"""
        response = client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': '生成一份关于AI的PPT'
        })
        
        data = assert_success_response(response, 201)
        assert 'project_id' in data['data']
        assert data['data']['status'] == 'DRAFT'
    
    def test_create_project_outline_mode(self, client):
        """测试从大纲创建项目"""
        response = client.post('/api/projects', json={
            'creation_type': 'outline',
            'outline_text': '第一页：介绍\n- 要点1\n\n第二页：方案\n- 要点2'
        })
        
        data = assert_success_response(response, 201)
        assert 'project_id' in data['data']

    @pytest.mark.parametrize('payload, expected_message', [
        (
            {'creation_type': 'idea', 'idea_prompt': '  \n\t '},
            'idea_prompt must contain non-whitespace text',
        ),
        (
            {'creation_type': 'outline', 'outline_text': ''},
            'outline_text must contain non-whitespace text',
        ),
        (
            {'creation_type': 'descriptions', 'description_text': None},
            'description_text is required',
        ),
        (
            {'creation_type': 'descriptions', 'description_text': ['not text']},
            'description_text must be a string',
        ),
    ])
    def test_create_project_rejects_missing_blank_or_non_text_content(
        self, client, payload, expected_message
    ):
        response = client.post('/api/projects', json=payload)

        data = assert_error_response(response, 400)
        assert data['error']['message'] == expected_message

    def test_create_project_normalizes_selected_content_and_template_style(self, client):
        response = client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': '  AI 产品发布会  ',
            'outline_text': '不应写入当前模式',
            'template_style': '  极简商务风  ',
        })

        created = assert_success_response(response, 201)['data']
        project = assert_success_response(
            client.get(f"/api/projects/{created['project_id']}")
        )['data']
        assert project['idea_prompt'] == 'AI 产品发布会'
        assert project['outline_text'] is None
        assert project['template_style'] == '极简商务风'

    def test_create_project_rejects_non_text_template_style(self, client):
        response = client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': 'AI 产品发布会',
            'template_style': {'name': 'invalid'},
        })

        data = assert_error_response(response, 400)
        assert 'template_style' in data['error']['message']

    @pytest.mark.parametrize('template_style', ['', '   \n\t '])
    def test_create_project_normalizes_empty_template_style_to_none(
        self, client, template_style
    ):
        response = client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': 'AI 产品发布会',
            'template_style': template_style,
        })

        created = assert_success_response(response, 201)['data']
        project = assert_success_response(
            client.get(f"/api/projects/{created['project_id']}")
        )['data']
        assert project['template_style'] is None
    
    def test_create_project_missing_type(self, client):
        """测试缺少creation_type参数"""
        response = client.post('/api/projects', json={
            'idea_prompt': '测试'
        })
        
        # 应该返回错误
        assert response.status_code in [400, 422]
    
    def test_create_project_invalid_type(self, client):
        """测试无效的creation_type"""
        response = client.post('/api/projects', json={
            'creation_type': 'invalid_type',
            'idea_prompt': '测试'
        })
        
        assert response.status_code in [400, 422]


class TestPageBatchCreate:
    """页面批量创建测试"""

    def test_batch_create_pages_preserves_request_order_and_shifts_existing_pages(self, client):
        response = client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': '批量导入测试'
        })
        data = assert_success_response(response, 201)
        project_id = data['data']['project_id']

        first_page = assert_success_response(client.post(f'/api/projects/{project_id}/pages', json={
            'order_index': 0,
            'outline_content': {'title': '原始第一页', 'points': ['已有内容']},
        }), 201)['data']
        second_page = assert_success_response(client.post(f'/api/projects/{project_id}/pages', json={
            'order_index': 1,
            'outline_content': {'title': '原始第二页', 'points': ['已有内容']},
        }), 201)['data']

        response = client.post(f'/api/projects/{project_id}/pages/batch', json={
            'pages': [
                {
                    'order_index': 1,
                    'part': '导入章节',
                    'outline_content': {'title': '导入第一页', 'points': ['A']},
                    'description_content': {'text': '第一页描述'},
                },
                {
                    'order_index': 2,
                    'outline_content': {'title': '导入第二页', 'points': ['B']},
                },
            ]
        })

        created = assert_success_response(response, 201)['data']
        assert [page['outline_content']['title'] for page in created] == ['导入第一页', '导入第二页']
        assert created[0]['status'] == 'DESCRIPTION_GENERATED'
        assert created[0]['part'] == '导入章节'

        project = assert_success_response(client.get(f'/api/projects/{project_id}'))['data']
        pages = sorted(project['pages'], key=lambda page: page['order_index'])

        assert [page['outline_content']['title'] for page in pages] == [
            '原始第一页',
            '导入第一页',
            '导入第二页',
            '原始第二页',
        ]
        assert [page['order_index'] for page in pages] == [0, 1, 2, 3]
        assert pages[0]['page_id'] == first_page['page_id']
        assert pages[3]['page_id'] == second_page['page_id']

    def test_batch_create_pages_rejects_empty_payload(self, client):
        response = client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': '批量导入测试'
        })
        data = assert_success_response(response, 201)
        project_id = data['data']['project_id']

        response = client.post(f'/api/projects/{project_id}/pages/batch', json={'pages': []})

        assert response.status_code == 400

    @pytest.mark.parametrize('page_payload', [
        {'order_index': '1', 'outline_content': {'title': 'bad'}},
        {'order_index': 1, 'outline_content': 'bad'},
        {'order_index': 1, 'description_content': 'bad'},
    ])
    def test_batch_create_pages_validates_payload_types(self, client, page_payload):
        response = client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': '批量导入测试'
        })
        data = assert_success_response(response, 201)
        project_id = data['data']['project_id']

        response = client.post(f'/api/projects/{project_id}/pages/batch', json={
            'pages': [page_payload]
        })

        assert response.status_code == 400

    def test_batch_create_pages_allows_null_optional_content(self, client):
        response = client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': '批量导入测试'
        })
        data = assert_success_response(response, 201)
        project_id = data['data']['project_id']

        response = client.post(f'/api/projects/{project_id}/pages/batch', json={
            'pages': [{
                'order_index': 0,
                'outline_content': None,
                'description_content': None,
            }]
        })

        created = assert_success_response(response, 201)['data']
        assert created[0]['status'] == 'DRAFT'
        assert created[0]['outline_content'] is None
        assert created[0]['description_content'] is None


class TestProjectGet:
    """项目获取测试"""
    
    def test_get_project_success(self, client, sample_project):
        """测试获取项目成功"""
        if not sample_project:
            pytest.skip("项目创建失败")
        
        project_id = sample_project['project_id']
        response = client.get(f'/api/projects/{project_id}')
        
        data = assert_success_response(response)
        assert data['data']['project_id'] == project_id
    
    def test_get_project_not_found(self, client):
        """测试获取不存在的项目"""
        response = client.get('/api/projects/non-existent-id')
        
        assert response.status_code == 404
    
    def test_get_project_invalid_id_format(self, client):
        """测试无效的项目ID格式"""
        response = client.get('/api/projects/invalid!@#$%id')
        
        # 可能返回404或400
        assert response.status_code in [400, 404]


class TestResourceConcurrency:
    def test_image_limiter_allows_more_than_global_four_workers(self, app):
        """图片资源并发应由 image limiter 控制，而不是被旧的全局 4 worker 提前卡住。"""
        from services.task_manager import (
            TaskManager,
            ResourceLimiter,
        )

        limiter = ResourceLimiter("image-test", 8)
        executor = ThreadPoolExecutor(max_workers=10)
        started = []
        active = 0
        peak_active = 0
        gate = threading.Event()
        state_lock = threading.Lock()

        def worker(i: int):
            nonlocal active, peak_active
            with limiter.slot(f"page-{i}"):
                with state_lock:
                    started.append(i)
                    active += 1
                    peak_active = max(peak_active, active)
                gate.wait(timeout=5)
                with state_lock:
                    active -= 1

        futures = [executor.submit(worker, i) for i in range(8)]

        deadline = time.time() + 2
        while time.time() < deadline:
            with state_lock:
                if len(started) == 8:
                    break
            time.sleep(0.05)

        gate.set()
        for future in futures:
            future.result(timeout=5)
        executor.shutdown(wait=True)

        assert len(started) == 8
        assert peak_active == 8

    def test_shared_task_pool_no_longer_caps_single_page_image_tasks_at_four(self, app):
        """即使共享后台池只有 4 个旧行为，图片任务也应由 image limiter 决定并发。"""
        from models import db, Project, Page
        from controllers import page_controller as page_controller_module
        from services import task_manager as task_manager_module
        from services.task_manager import sync_resource_limits

        class SlowAIService:
            def extract_image_urls_from_markdown(self, _text):
                return []

            def generate_image_prompt(self, *args, **kwargs):
                return "prompt"

            def generate_image(self, *args, **kwargs):
                time.sleep(0.3)
                from PIL import Image
                return Image.new('RGB', (32, 32), color='blue')

        with app.app_context():
            app.config['MAX_IMAGE_WORKERS'] = 8
            app.config['MAX_DESCRIPTION_WORKERS'] = 2
            sync_resource_limits(2, 8)

            project = Project(
                id='proj-concurrency',
                creation_type='idea',
                idea_prompt='test',
                template_style='clean',
                image_aspect_ratio='16:9',
                status='DRAFT',
            )
            db.session.add(project)

            pages = []
            for i in range(5):
                page = Page(project_id=project.id, order_index=i, status='DESCRIPTION_GENERATED')
                page.set_outline_content({'title': f'Page {i+1}', 'points': []})
                page.set_description_content({'text': f'Description {i+1}'})
                db.session.add(page)
                pages.append(page)

            db.session.commit()

            client = app.test_client()
            task_ids = []

            def fake_save_image_with_version(_image, _project_id, _page_id, _file_service, page_obj=None, image_format='PNG'):
                if page_obj:
                    page_obj.generated_image_path = f"generated/{_page_id}.png"
                    page_obj.status = 'COMPLETED'
                return (f"generated/{_page_id}.png", 1)

            with (
                patch.object(page_controller_module, 'get_ai_service', return_value=SlowAIService()),
                patch.object(task_manager_module, 'save_image_with_version', side_effect=fake_save_image_with_version),
            ):
                for page in pages:
                    response = client.post(
                        f'/api/projects/{project.id}/pages/{page.id}/generate/image',
                        json={'force_regenerate': True},
                    )
                    data = assert_success_response(response, 202)
                    task_ids.append(data['data']['task_id'])

                deadline = time.time() + 1.5
                processed = 0
                while time.time() < deadline:
                    statuses = [client.get(f'/api/projects/{project.id}/tasks/{task_id}').get_json()['data']['status'] for task_id in task_ids]
                    processed = sum(status in {'PROCESSING', 'COMPLETED'} for status in statuses)
                    if processed >= 5:
                        break
                    time.sleep(0.05)

                assert processed >= 5

                completion_deadline = time.time() + 3
                while time.time() < completion_deadline:
                    statuses = [client.get(f'/api/projects/{project.id}/tasks/{task_id}').get_json()['data']['status'] for task_id in task_ids]
                    if all(status == 'COMPLETED' for status in statuses):
                        break
                    time.sleep(0.05)

                assert all(status == 'COMPLETED' for status in statuses)


class TestProjectOutlineStream:
    """流式大纲生成测试"""

    def test_flatten_outline_preserves_falsy_parent_part_values(self):
        """父级 part 即使是空字符串或 None，也应像旧逻辑一样覆盖子页 part"""
        from services.ai_service import AIService

        service = AIService.__new__(AIService)

        pages = service.flatten_outline([
            {'part': '', 'pages': [{'title': '空分组', 'points': []}]},
            {'part': None, 'pages': [{'title': '无分组', 'points': [], 'part': '子页分组'}]},
        ])

        assert pages[0]['part'] == ''
        assert pages[1]['part'] is None

    def test_flatten_outline_strips_title_and_part_whitespace(self):
        """归一化时应清理标题和分组名首尾空白"""
        from services.ai_service import AIService

        service = AIService.__new__(AIService)

        pages = service.flatten_outline([
            {'title': '  直接页面  ', 'points': [], 'part': '  子页分组  '},
            {'part': '  父级分组  ', 'pages': [{'title': '  分组页面  ', 'points': []}]},
        ])

        assert pages[0]['title'] == '直接页面'
        assert pages[0]['part'] == '子页分组'
        assert pages[1]['title'] == '分组页面'
        assert pages[1]['part'] == '父级分组'

    def test_flatten_outline_drops_blank_points_from_ai_output(self):
        """AI 返回的空白/None 要点不应落成空 bullet 或字符串 None"""
        from services.ai_service import AIService

        service = AIService.__new__(AIService)

        pages = service.flatten_outline([
            {'title': '清理要点', 'points': ['  有效要点  ', None, '', '   ']},
            {'title': '字符串要点', 'points': '  单个要点  '},
            {'title': '空字符串要点', 'points': '   '},
        ])

        assert pages[0]['points'] == ['有效要点']
        assert pages[1]['points'] == ['单个要点']
        assert pages[2]['points'] == []

    def test_from_description_normalizes_string_outline_pages_after_count_mismatch(self, client, app, monkeypatch):
        """从描述生成应兼容 AI 返回字符串页，并在页数不匹配时不因 page_data.get 崩溃"""
        response = client.post('/api/projects', json={
            'creation_type': 'descriptions',
            'description_text': '第一页：封面。第二页：总结。'
        })
        data = assert_success_response(response, 201)
        project_id = data['data']['project_id']

        class FakeAIService:
            def parse_description_to_outline(self, project_context, language=None):
                return ['封面页', '总结页']

            def parse_description_to_page_descriptions(self, project_context, outline, language=None):
                return [f'页面描述 {index}' for index in range(16)]

            def flatten_outline(self, outline):
                from services.ai_service import AIService
                service = AIService.__new__(AIService)
                return AIService.flatten_outline(service, outline)

        monkeypatch.setattr('controllers.project_controller.get_ai_service', lambda: FakeAIService())

        generate_response = client.post(
            f'/api/projects/{project_id}/generate/from-description',
            json={'language': 'zh'},
        )

        data = assert_success_response(generate_response)
        assert len(data['data']['pages']) == 2
        assert data['data']['pages'][0]['outline_content'] == {'title': '封面页', 'points': []}
        assert data['data']['pages'][0]['description_content']['text'] == '页面描述 0'

        with app.app_context():
            from models import Page, Project
            project = Project.query.get(project_id)
            pages = Page.query.filter_by(project_id=project_id).order_by(Page.order_index).all()

            assert project.status == 'DESCRIPTIONS_GENERATED'
            assert len(pages) == 2
            assert pages[1].get_outline_content() == {'title': '总结页', 'points': []}
            assert pages[1].get_description_content()['text'] == '页面描述 1'

    def test_description_stream_prompt_uses_latest_description_format(self):
        """从描述生成的 SSE prompt 应对齐最新页面描述格式，而不是旧版页面标题/页面文字格式"""
        from services.ai_service import ProjectContext
        from services.prompts import get_description_to_outline_prompt_markdown

        context = ProjectContext({
            'creation_type': 'descriptions',
            'description_text': '第一页：介绍主题',
        })

        prompt = get_description_to_outline_prompt_markdown(
            context,
            language='zh',
            extra_fields=['配图与素材'],
        )

        assert '<!-- PAGE_DESCRIPTION -->' in prompt
        assert '--- 页面文字 ---' in prompt
        assert '--- 页面文字结束 ---' in prompt
        # 素材引用并入"配图与素材"字段，不再有独立的"图片素材"段
        assert '图片素材：' not in prompt
        assert '配图与素材：' in prompt
        assert '页面标题：' not in prompt

    def test_outline_stream_parses_legacy_outline_only_markdown(self):
        """普通大纲 SSE 仍兼容只含标题和要点的 Markdown 输出"""
        from services.ai_service import AIService, ProjectContext

        class FakeTextProvider:
            def generate_text_stream(self, prompt, thinking_budget=0):
                yield '# 第一章\n## 第一页\n- 要点1\n一句补充\n## 第二页\n- 要点2\n<!-- END -->'

        service = AIService(text_provider=FakeTextProvider(), image_provider=None, caption_provider=None)
        context = ProjectContext({
            'creation_type': 'outline',
            'outline_text': '第一页\n- 要点1\n第二页\n- 要点2',
        })

        pages = list(service.generate_outline_stream(context, language='zh'))

        assert pages[:-1] == [
            {'title': '第一页', 'points': ['要点1', '一句补充'], 'part': '第一章'},
            {'title': '第二页', 'points': ['要点2'], 'part': '第一章'},
        ]
        assert pages[-1] == {'__stream_complete__': True}

    def test_outline_stream_ignores_deck_title_before_cover(self):
        """SSE 流式解析：封面前的 deck 级 H1 文档标题不得污染封面 part；
        封面之后合法的 # Part 分节仍需生效。"""
        from services.ai_service import AIService, ProjectContext

        class FakeTextProvider:
            def generate_text_stream(self, prompt, thinking_budget=0):
                yield (
                    '# 决策汇报：AI 推理架构的战略选择\n'
                    '## 决策汇报：AI 推理架构的战略选择\n'
                    '- 副标题与汇报人信息\n'
                    '# 第一部分：经济性分析\n'
                    '## 现有支出呈指数级增长\n'
                    '- 成本失控风险，亟需替代方案\n'
                    '<!-- END -->'
                )

        service = AIService(text_provider=FakeTextProvider(), image_provider=None, caption_provider=None)
        context = ProjectContext({
            'creation_type': 'outline',
            'outline_text': 'x',
        })

        pages = list(service.generate_outline_stream(context, language='zh'))
        content = pages[:-1]

        assert len(content) == 2
        # 封面页：deck 标题被忽略，不产生 part
        assert content[0]['title'] == '决策汇报：AI 推理架构的战略选择'
        assert 'part' not in content[0]
        # 封面之后的合法分节仍然生效
        assert content[1].get('part') == '第一部分：经济性分析'
        assert pages[-1] == {'__stream_complete__': True}

    def test_description_stream_parser_binds_description_to_same_page(self):
        """描述 SSE 新格式应把同一页的大纲和页面描述绑定在同一个结果里"""
        from services.ai_service import AIService, ProjectContext

        class FakeTextProvider:
            def generate_text_stream(self, prompt, thinking_budget=0):
                yield (
                    '## 第一页\n'
                    '<!-- OUTLINE_POINTS -->\n'
                    '- Establish the page purpose and connect the audience from context to the main argument.\n'
                    '<!-- PAGE_DESCRIPTION -->\n'
                    '--- 页面文字 ---\n'
                    '- 背景和目标\n'
                    '\n--- 页面文字结束 ---\n'
                    '\n图片素材：\n'
                    '使用一张简洁的背景图\n'
                    '\n视觉元素：关键指标卡片\n'
                    '<!-- PAGE_END -->\n'
                    '<!-- END -->'
                )

        service = AIService(text_provider=FakeTextProvider(), image_provider=None, caption_provider=None)
        context = ProjectContext({
            'creation_type': 'descriptions',
            'description_text': '第一页：背景和目标',
        })

        pages = list(service.generate_outline_stream(context, language='zh'))

        assert pages[0]['title'] == '第一页'
        assert pages[0]['points'] == ['Establish the page purpose and connect the audience from context to the main argument.']
        assert '--- 页面文字 ---' in pages[0]['description_text']
        assert '页面标题：' not in pages[0]['description_text']
        assert pages[0]['extra_fields']['视觉元素'] == '关键指标卡片'
        assert pages[-1] == {'__stream_complete__': True}

    def test_description_stream_persists_outline_and_description(self, client, app, monkeypatch):
        """从描述生成应通过同一条 SSE 流落库大纲和页面描述，避免两次拆分页数不一致"""
        response = client.post('/api/projects', json={
            'creation_type': 'descriptions',
            'description_text': '第一页：介绍主题。第二页：展开方案。'
        })
        data = assert_success_response(response, 201)
        project_id = data['data']['project_id']

        class FakeAIService:
            def generate_outline_stream(self, project_context, language=None):
                yield {
                    'title': '介绍主题',
                    'points': ['背景', '目标'],
                    'description_text': '--- 页面文字 ---\n- 背景\n- 目标\n\n--- 页面文字结束 ---',
                    'extra_fields': {'视觉元素': '背景图'},
                }
                yield {
                    'title': '展开方案',
                    'points': ['路径', '结果'],
                    'description_text': '--- 页面文字 ---\n- 路径\n- 结果\n\n--- 页面文字结束 ---',
                }
                yield {'__stream_complete__': True}

        monkeypatch.setattr('controllers.project_controller.get_ai_service', lambda: FakeAIService())

        stream_response = client.post(
            f'/api/projects/{project_id}/generate/outline/stream',
            json={'language': 'zh'},
            buffered=True,
        )
        assert stream_response.status_code == 200
        body = stream_response.get_data(as_text=True)

        assert 'event: page' in body
        assert 'description_text' in body
        assert 'event: done' in body

        with app.app_context():
            from models import Page, Project
            project = Project.query.get(project_id)
            pages = Page.query.filter_by(project_id=project_id).order_by(Page.order_index).all()

            assert project.status == 'DESCRIPTIONS_GENERATED'
            assert len(pages) == 2
            assert pages[0].get_outline_content() == {'title': '介绍主题', 'points': ['背景', '目标']}
            assert pages[0].get_description_content()['text'].startswith('--- 页面文字 ---')
            assert pages[0].get_description_content()['extra_fields'] == {'视觉元素': '背景图'}
            assert pages[1].get_outline_content()['title'] == '展开方案'


class TestProjectUpdate:
    """项目更新测试"""
    
    def test_update_project_status(self, client, sample_project):
        """测试更新项目状态"""
        if not sample_project:
            pytest.skip("项目创建失败")
        
        project_id = sample_project['project_id']
        response = client.put(f'/api/projects/{project_id}', json={
            'status': 'GENERATING'
        })
        
        # 状态更新应该成功
        assert response.status_code == 200
        data = response.get_json()
        assert data['success'] is True

    def test_update_project_title(self, client, sample_project):
        """测试更新项目标题不影响 idea_prompt"""
        if not sample_project:
            pytest.skip("项目创建失败")

        project_id = sample_project['project_id']
        get_before = client.get(f'/api/projects/{project_id}')
        before_data = assert_success_response(get_before)

        response = client.put(f'/api/projects/{project_id}', json={
            'project_title': '新的项目标题'
        })

        data = assert_success_response(response)
        assert data['data']['project_title'] == '新的项目标题'
        assert data['data']['idea_prompt'] == before_data['data']['idea_prompt']

    def test_update_project_reorders_all_pages(self, client, sample_project):
        """测试完整 pages_order 正常更新页面顺序并保持唯一连续的 order_index"""
        project_id = sample_project['project_id']

        empty_reorder = client.put(f'/api/projects/{project_id}', json={'pages_order': []})
        assert_success_response(empty_reorder)

        created_ids = []
        for idx, title in enumerate(['Page A', 'Page B', 'Page C']):
            res = client.post(f'/api/projects/{project_id}/pages', json={
                'order_index': idx,
                'outline_content': {'title': title, 'points': []},
            })
            created_ids.append(assert_success_response(res, 201)['data']['page_id'])

        new_order = [created_ids[2], created_ids[0], created_ids[1]]
        response = client.put(f'/api/projects/{project_id}', json={
            'pages_order': new_order,
        })
        updated = assert_success_response(response)['data']
        assert [(p['page_id'], p['order_index']) for p in updated['pages']] == [
            (created_ids[2], 0),
            (created_ids[0], 1),
            (created_ids[1], 2),
        ]

        fetched = assert_success_response(client.get(f'/api/projects/{project_id}'))['data']
        assert [(p['page_id'], p['order_index']) for p in fetched['pages']] == [
            (created_ids[2], 0),
            (created_ids[0], 1),
            (created_ids[1], 2),
        ]

    def test_update_project_rejects_partial_pages_order_without_mutating_state(self, client):
        """不完整的 pages_order 应返回 400，且不产生重复 order_index 或污染同请求其他字段"""
        create_res = client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': 'Partial reorder test',
        })
        project_id = assert_success_response(create_res, 201)['data']['project_id']
        assert_success_response(client.put(
            f'/api/projects/{project_id}',
            json={'project_title': 'Original Title'},
        ))

        page_a = assert_success_response(client.post(f'/api/projects/{project_id}/pages', json={
            'order_index': 0,
            'part': 'Alpha',
            'outline_content': {'title': 'A', 'points': []},
        }), 201)['data']
        page_b = assert_success_response(client.post(f'/api/projects/{project_id}/pages', json={
            'order_index': 1,
            'part': 'Beta',
            'outline_content': {'title': 'B', 'points': []},
        }), 201)['data']

        for partial_order in ([page_b['page_id']], []):
            response = client.put(f'/api/projects/{project_id}', json={
                'project_title': 'Should Not Persist',
                'pages_order': partial_order,
            })
            err = assert_error_response(response, 400)
            assert err['error']['code'] == 'INVALID_REQUEST'

        fetched = assert_success_response(client.get(f'/api/projects/{project_id}'))['data']
        assert fetched['project_title'] == 'Original Title'
        assert [(p['page_id'], p['order_index'], p['part']) for p in fetched['pages']] == [
            (page_a['page_id'], 0, 'Alpha'),
            (page_b['page_id'], 1, 'Beta'),
        ]

    def test_update_project_rejects_duplicate_unknown_or_invalid_pages_order(
        self, client, sample_project
    ):
        """重复、跨项目/未知 ID 或非字符串数组的 pages_order 应被拒绝且保持原顺序不变"""
        project_id = sample_project['project_id']
        page_a = assert_success_response(client.post(f'/api/projects/{project_id}/pages', json={
            'order_index': 0,
            'outline_content': {'title': 'A', 'points': []},
        }), 201)['data']
        page_b = assert_success_response(client.post(f'/api/projects/{project_id}/pages', json={
            'order_index': 1,
            'outline_content': {'title': 'B', 'points': []},
        }), 201)['data']

        other_project_id = assert_success_response(client.post('/api/projects', json={
            'creation_type': 'idea',
            'idea_prompt': 'Other project',
        }), 201)['data']['project_id']
        foreign_page = assert_success_response(client.post(
            f'/api/projects/{other_project_id}/pages',
            json={'order_index': 0, 'outline_content': {'title': 'Foreign', 'points': []}},
        ), 201)['data']

        invalid_orders = [
            [page_a['page_id'], page_a['page_id']],
            [page_b['page_id'], page_a['page_id'], page_b['page_id']],
            [page_b['page_id'], 'non-existent-page-id'],
            ['non-existent-page-id', page_a['page_id'], page_b['page_id']],
            [page_b['page_id'], foreign_page['page_id']],
            None,
            'not-a-list',
            [123, 456],
            [''],
        ]

        for invalid_order in invalid_orders:
            response = client.put(f'/api/projects/{project_id}', json={
                'pages_order': invalid_order,
            })
            err = assert_error_response(response, 400)
            assert err['error']['code'] == 'INVALID_REQUEST'

        fetched = assert_success_response(client.get(f'/api/projects/{project_id}'))['data']
        assert [(p['page_id'], p['order_index']) for p in fetched['pages']] == [
            (page_a['page_id'], 0),
            (page_b['page_id'], 1),
        ]


class TestProjectDelete:
    """项目删除测试"""
    
    def test_delete_project_success(self, client, sample_project):
        """测试删除项目成功"""
        if not sample_project:
            pytest.skip("项目创建失败")
        
        project_id = sample_project['project_id']
        response = client.delete(f'/api/projects/{project_id}')
        
        data = assert_success_response(response)
        
        # 确认项目已删除
        get_response = client.get(f'/api/projects/{project_id}')
        assert get_response.status_code == 404
    
    def test_delete_project_not_found(self, client):
        """测试删除不存在的项目"""
        response = client.delete('/api/projects/non-existent-id')
        
        assert response.status_code == 404
