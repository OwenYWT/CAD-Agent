"""
Tests for the 2D (ezdxf/DXF) pipeline.
Unit tests that verify code filter, prompt selection, and mode routing.
"""
import pytest

from app.sandbox.code_filter import validate_code


class TestDxfCodeValidation:
    """Verify that ezdxf-only code (no cadquery) passes validation."""

    def test_pure_ezdxf_code(self):
        code = """\
import ezdxf
doc = ezdxf.new()
msp = doc.modelspace()
msp.add_circle((0, 0), radius=25)
doc.saveas("/tmp/output/result.dxf")
"""
        ok, msg = validate_code(code)
        assert ok, f"Pure ezdxf code should pass validation: {msg}"

    def test_ezdxf_with_math(self):
        code = """\
import ezdxf
import math
doc = ezdxf.new()
msp = doc.modelspace()
r = 25
for i in range(6):
    angle = math.radians(60 * i)
    msp.add_line((0, 0), (r * math.cos(angle), r * math.sin(angle)))
doc.saveas("/tmp/output/result.dxf")
"""
        ok, msg = validate_code(code)
        assert ok, f"ezdxf+math code should pass: {msg}"

    def test_ezdxf_rejects_os_import(self):
        code = """\
import ezdxf
import os
doc = ezdxf.new()
"""
        ok, msg = validate_code(code)
        assert not ok

    def test_ezdxf_with_numpy(self):
        code = """\
import ezdxf
import numpy as np
doc = ezdxf.new()
msp = doc.modelspace()
pts = np.array([(0,0), (10,0), (10,10), (0,10)])
msp.add_lwpolyline(pts.tolist(), close=True)
doc.saveas("/tmp/output/result.dxf")
"""
        ok, msg = validate_code(code)
        assert ok


class TestDxfPromptSelection:
    """Verify 2D prompt is used for 2D plans."""

    def test_ezdxf_prompt_exists(self):
        from app.agent.prompts import EZDXF_CODEGEN_PROMPT
        assert "ezdxf" in EZDXF_CODEGEN_PROMPT.lower() or "dxf" in EZDXF_CODEGEN_PROMPT.lower()

    def test_ezdxf_prompt_has_examples_placeholder(self):
        from app.agent.prompts import EZDXF_CODEGEN_PROMPT
        assert "{examples}" in EZDXF_CODEGEN_PROMPT

    @pytest.mark.asyncio
    async def test_dxf_generation_and_repair_keep_user_scope_without_cadquery_examples(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.agent.code_gen import CodeGenerator
        from app.models.schemas import CADPlan

        generator = CodeGenerator()
        generator._client = AsyncMock()
        create = generator._client.chat.completions.create
        create.return_value = SimpleNamespace(choices=[
            SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="import ezdxf"))
        ])
        example = {"description": "三维盒体", "code": "result = cq.Workplane().box(90, 50, 20)"}
        objective = "画面宽 8 米的二维平面图，不要家具"
        revision = "只把入户门移到东侧"
        drawing = CADPlan(description="平面图", part_type="profile_2d", features=[],
                          dimensions={"envelope_width_mm": 8000}, constraints=[revision])
        code = await generator.generate_2d(drawing, [example], [{"role": "user", "content": objective}])
        await generator.fix_error(code, {"type": "GeometryError", "message": "ARC 3E"}, plan=drawing)
        solid = CADPlan(description="盒体", part_type="box", features=[], dimensions={"length": 90})
        await generator.generate(solid, [example], [])

        draw, repair, model = [call.kwargs["messages"] for call in create.await_args_list]
        system = draw[0]["content"]
        assert "import ezdxf" in system
        assert example["code"] not in system
        assert "明确修订" in system
        assert objective in draw[1]["content"] and revision in draw[1]["content"]
        assert repair[0]["content"].startswith(system)
        assert "ARC 3E" in repair[0]["content"] and revision in repair[0]["content"]
        assert example["code"] in model[0]["content"]


class TestExecutorModeRouting:
    """Verify executor passes mode correctly."""

    def test_executor_accepts_2d_mode(self):
        from app.sandbox.executor import CadQueryExecutor
        executor = CadQueryExecutor()
        # Just verify the method signature accepts mode="2d"
        import inspect
        sig = inspect.signature(executor.execute)
        assert "mode" in sig.parameters
        assert sig.parameters["mode"].default == "3d"
