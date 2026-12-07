"""Progress-focused limits for financial contract compilation.

The job's explicitly authorized token, time and request budget remains the
hard resource boundary. These values give a real, unresolved task room to
finish; they never waive a source or money invariant or imply a PASS.
"""
from __future__ import annotations

import math

DEFAULT_JOB_SECONDS = 240 * 60
DEFAULT_MODEL_STEPS = 2000
MAX_STEP_CONTINUATIONS = 8
LOCAL_INITIAL_ATTEMPTS = 6
LOCAL_FAILURE_BACKSTOP = 32
LOCAL_DISTINCT_VERSIONS_PER_ISSUE = 6
STRUCTURAL_ATTEMPTS = 6
PROTOCOL_ATTEMPTS = 6
JSON_RECOVERY_ATTEMPTS = 3
VERDICT_RECOVERY_ATTEMPTS = 3
SOURCE_REVIEW_ATTEMPTS = 6
FINAL_REVIEW_PROTOCOL_ATTEMPTS = 4
RUNTIME_DISTINCT_REPAIR_LIMIT = 8
LOCAL_SAME_INPUT_ROUND_LIMIT = 4
EPISODE_DISTINCT_REPAIR_LIMIT = 16
TIMEOUT_RECOVERIES_PER_JOB = 16
MAX_RECOVERY_WALL_SECONDS = 1200
MAX_SCOPED_OUTPUT = 65536


def request_allowance(model, *, think, semantic, packet=None, length_floor=0):
    """A roomy initial allowance, progressive growth after a *real* cutoff.

    Respect any known provider output maximum and remaining actual context.
    Unknown provider limits are not asserted to exist. The caller still
    checks the complete packet and reserves this exact allowance in advance.
    """
    base=32768 if semantic else 24576 if think else 12288
    configured=getattr(model,'think_max_tokens',0) if think else 0
    output=min(MAX_SCOPED_OUTPUT,max(base,int(configured or 0),int(length_floor or 0)))
    if advertised:=getattr(model,'_max_output_tokens',None):
        output=min(output,int(advertised))
    window=getattr(model,'_ctx',None) or getattr(model,'ctx',None)
    if packet is not None and window:
        from bonus_agent.context import estimate_tokens
        estimated=math.ceil(estimate_tokens(packet)*max(1.,getattr(model,'_context_token_ratio',0)*1.2))
        available=int(window)-estimated
        if available>=min(4096,output):output=min(output,available)
        # When the input already exceeds the window, the ordinary guard will
        # request decomposition. Also avoid sending a knowingly tiny answer
        # window for a large structured review. Never manufacture room by
        # dropping evidence.
    configured_wall=getattr(model,'think_timeout' if think else 'timeout',0) or 0
    wall=max(600 if semantic else 420 if think else 300,float(configured_wall))
    return wall,max(1,output)


def next_output_floor(actual):
    """Two materially different allowances, not repeated 16K requests."""
    return min(MAX_SCOPED_OUTPUT,max(int(actual)+4096,int(actual)*2))
