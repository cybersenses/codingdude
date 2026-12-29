"""`models.context_limit` belongs to the main model, not to every model.

A 40,960 override for `local:qwen3-8b` was charged to the configured
`deepseek:deepseek-flash` too, and the #462 guard refused the 128k cloud
model as if it were the local one.
"""

from codingdude.context import known_model_limit, model_limit_for
from codingdude.run_pipeline import override_applies


def test_main_model_takes_the_override():
    assert override_applies('local:qwen3-8b', 'qwen3-8b')
    assert override_applies('local:qwen3-8b', 'local:qwen3-8b')


def test_a_known_other_model_keeps_its_own_window():
    assert not override_applies('local:qwen3-8b', 'deepseek-flash')
    limit = model_limit_for(
        'deepseek-flash',
        40_960 if override_applies('local:qwen3-8b', 'deepseek-flash') else None,
    )
    assert limit == 1_000_000


def test_an_unrecognised_model_takes_the_override():
    assert known_model_limit('function:scripted') is None
    assert override_applies('local:qwen3-8b', 'function:scripted')


def test_a_known_main_model_still_takes_the_override():
    # An operator capping a cloud model on purpose keeps that cap.
    assert override_applies('zai:glm-5', 'glm-5')
