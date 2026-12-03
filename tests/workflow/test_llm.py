import json
import httpx
import pytest
from image_to_3d_print.workflow.llm import LanguageModel
from image_to_3d_print.workflow.repair_review import propose_repair
from image_to_3d_print.jobs.config import LLMConfig
from image_to_3d_print.schemas.task import ModelTaskRequest
from image_to_3d_print.schemas.common import CheckResult, MeshInspection, REQUIRED_CHECKS
from image_to_3d_print.tools import ToolFailure


def context(service, request):
    run = service.create(ModelTaskRequest.model_validate(request))['run_id']
    return service.store.row(run)['context']


def mock_http(monkeypatch, reply):
    original = httpx.Client
    seen = []
    def handler(request):
        seen.append(json.loads(request.content))
        assert request.headers['Authorization'] == 'Bearer fixture-key'
        return httpx.Response(200, json=reply)
    monkeypatch.setattr('image_to_3d_print.workflow.llm.httpx.Client',
        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setenv('I3D_LLM_API_KEY', 'fixture-key')
    return seen


def valid_reply(content=None):
    return {'usage': {'prompt_tokens': 100, 'completion_tokens': 30}, 'choices': [{'message': {'content': json.dumps(
        content or {'height_value': 8., 'height_unit': 'cm', 'scale_source': 'user_target', 'up_axis': 'z',
            'questions': ['请确认方向'], 'explanation': '测试替身输出'}, ensure_ascii=False)}}]}


def test_real_adapter_with_marked_mock_transport_and_budgets(setup_service, monkeypatch):
    service, settings, request, _ = setup_service
    seen = mock_http(monkeypatch, valid_reply())
    model = LanguageModel(LLMConfig(base_url='https://fixture.invalid/v1', model='TEST_FIXTURE'))
    ctx = context(service, request)
    for _ in range(4):
        result = model.call(ctx, service.store, 'parse', {'text': '8厘米高'})
        assert result.height_value == 8. and not hasattr(result, 'confirmed')
    assert ctx['llm']['calls'] == 4 and ctx['llm']['input_tokens'] == 400
    assert ctx['llm']['output_tokens'] == 120 and ctx['llm']['cost'] is None
    assert len(seen) == 4 and all(s['max_tokens'] <= 2048 for s in seen)
    with pytest.raises(ToolFailure): model.call(ctx, service.store, 'parse', {'text': 'more'})
    assert len(seen) == 4


def test_reject_llm_tool_and_confirmation_fields(setup_service, monkeypatch):
    service, settings, request, _ = setup_service
    seen = mock_http(monkeypatch, valid_reply({'confirmed': True, 'command': 'run shell'}))
    ctx = context(service, request)
    with pytest.raises(ToolFailure) as error:
        LanguageModel(LLMConfig(base_url='https://fixture.invalid', model='TEST_FIXTURE')).call(ctx, service.store, 'parse', {})
    assert error.value.code == 'TOOL_UNAVAILABLE'
    assert len(seen) == 1


def test_missing_usage_blocks_future_calls(setup_service, monkeypatch):
    service, settings, request, _ = setup_service
    reply = valid_reply()
    reply.pop('usage')
    seen = mock_http(monkeypatch, reply)
    ctx = context(service, request)
    model = LanguageModel(LLMConfig(base_url='https://fixture.invalid', model='TEST_FIXTURE'))
    with pytest.raises(ToolFailure): model.call(ctx, service.store, 'parse', {})
    assert not ctx['llm']['usage_complete'] and ctx['llm']['reserved_tokens'] > 0
    with pytest.raises(ToolFailure): model.call(ctx, service.store, 'parse', {})
    assert len(seen) == 1


def test_prompt_budget_prevents_request(setup_service, monkeypatch):
    service, settings, request, _ = setup_service
    seen = mock_http(monkeypatch, valid_reply())
    ctx = context(service, request)
    with pytest.raises(ToolFailure):
        LanguageModel(LLMConfig(base_url='https://fixture.invalid', model='TEST_FIXTURE')).call(ctx, service.store, 'parse', {'text': '长' * 5000})
    assert seen == [] and ctx['llm']['calls'] == 0


def test_timeout_is_not_retried_and_usage_unknown(setup_service, monkeypatch):
    service, settings, request, _ = setup_service
    original = httpx.Client
    calls = []
    def timeout(request):
        calls.append(request.url.path)
        raise httpx.ReadTimeout('TEST_FIXTURE timeout')
    monkeypatch.setenv('I3D_LLM_API_KEY', 'fixture-key')
    monkeypatch.setattr('image_to_3d_print.workflow.llm.httpx.Client',
        lambda **kwargs: original(transport=httpx.MockTransport(timeout), **kwargs))
    ctx = context(service, request)
    with pytest.raises(ToolFailure) as error:
        LanguageModel(LLMConfig(base_url='https://fixture.invalid', model='TEST_FIXTURE')).call(ctx, service.store, 'parse', {})
    assert error.value.code == 'TOOL_TIMEOUT' and len(calls) == 1
    assert ctx['llm']['records'][0]['input_tokens'] is None
    assert not ctx['llm']['usage_complete']


def test_graph_explanation_uses_evidence_and_not_final_status(setup_service, monkeypatch):
    from .conftest import FixtureTools, pump, review_image, review_print
    service, settings, request, _ = setup_service
    seen = mock_http(monkeypatch, valid_reply({'questions': [], 'explanation': 'TEST_FIXTURE基于检查记录的说明'}))
    configured = settings.model_copy(update={'llm': LLMConfig(base_url='https://fixture.invalid', model='TEST_FIXTURE')})
    tools = FixtureTools(monkeypatch)
    run = service.create(ModelTaskRequest.model_validate(request))['run_id']
    pump(service, configured, run, tools)
    review_image(service, run)
    pump(service, configured, run, tools)
    review_print(service, run)
    row = pump(service, configured, run, tools)
    assert row['status'] == 'waiting_for_input' and row['context']['pending']['kind'] == 'slicer'
    assert row['context']['explanation'].startswith('TEST_FIXTURE')
    assert len(seen) == 1 and row['context']['llm']['calls'] == 1
    assert 'wall_thickness' in seen[0]['messages'][1]['content']


def review_inputs(*, intersections=3, direction_errors=1):
    inspection = MeshInspection(mesh_version='m_current', unit='mm', volume_reason='fixture',
        component_count=1, watertight=True, normals_consistent=True, boundary_edge_count=0,
        non_manifold_edge_count=0, non_manifold_vertex_count=0,
        checks=[{'name': 'self_intersection', 'status': 'fail' if intersections else 'pass',
                 'value': intersections, 'tool_version': 'fixture', 'evidence_artifact_id': 'fixture'}])
    slicing = {'mesh_version': 'm_current', 'direction_errors': direction_errors}
    return inspection, slicing


def test_repair_review_only_considers_same_version_with_observed_failures():
    inspection, slicing = review_inputs(direction_errors=0)

    def unexpected_call(_):
        pytest.fail('证据不足时调用了AI')

    assert propose_repair(inspection, slicing, {}, unexpected_call) == ('no_matching_evidence', None)
    slicing['mesh_version'] = 'm_previous'
    with pytest.raises(ToolFailure, match='版本不一致'):
        propose_repair(inspection, slicing, {}, unexpected_call)


def test_repair_review_skips_model_after_complete_pass():
    inspection, slicing = review_inputs(intersections=0, direction_errors=0)
    boolean_checks = {'finite_coordinates', 'watertight', 'normals', 'build_volume', 'bed_contact'}
    checks = [CheckResult(name=name, status='pass', value=True if name in boolean_checks else 0,
                          tool_version='fixture', evidence_artifact_id='fixture') for name in sorted(REQUIRED_CHECKS)]
    inspection = inspection.model_copy(update={'dimensions_mm': [1., 1., 1.], 'checks': checks})
    assert inspection.ready_for_print
    slicing.update(passed=True, continuous_model=True, first_layer_segments=1)
    status, advice = propose_repair(inspection, slicing, {}, lambda _: pytest.fail('已通过的模型仍调用AI'))
    assert (status, advice) == ('already_passed', None)


def test_repair_review_selects_one_registered_operation(setup_service, monkeypatch):
    service, _, request, _ = setup_service
    ctx = context(service, request)
    reply = {'mesh_version': 'm_current', 'operation': 'relax_surface', 'reason': 'TEST_FIXTURE'}
    seen = mock_http(monkeypatch, valid_reply(reply))
    model = LanguageModel(LLMConfig(base_url='https://fixture.invalid', model='TEST_FIXTURE'))
    status, plan = propose_repair(*review_inputs(), {}, lambda evidence: model.call(
        ctx, service.store, 'repair_review', evidence))
    assert status == 'planned' and plan.operation == 'relax_surface'
    assert len(seen) == 1 and ctx['llm']['records'][0]['purpose'] == 'repair_review'
    assert 'wall_direction_errors' in seen[0]['messages'][1]['content']


@pytest.mark.parametrize('change, code', [({'command': 'arbitrary'}, 'TOOL_UNAVAILABLE'),
    ({'mesh_version': 'm_other'}, 'STATE_CONFLICT'), ({'operation': 'replace_file'}, 'TOOL_UNAVAILABLE')])
def test_repair_review_rejects_unregistered_actions_and_wrong_version(setup_service, monkeypatch, change, code):
    service, _, request, _ = setup_service
    ctx = context(service, request)
    reply = {'mesh_version': 'm_current', 'operation': 'relax_surface', 'reason': 'TEST_FIXTURE', **change}
    mock_http(monkeypatch, valid_reply(reply))
    model = LanguageModel(LLMConfig(base_url='https://fixture.invalid', model='TEST_FIXTURE'))
    with pytest.raises(ToolFailure) as error:
        propose_repair(*review_inputs(), {}, lambda evidence: model.call(ctx, service.store, 'repair_review', evidence))
    assert error.value.code == code
