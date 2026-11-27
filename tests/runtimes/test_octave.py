"""Unit + integration tests for :mod:`generic_grader.runtimes.octave`.

The Octave runtime spawns a subprocess.  We test in two layers:

* **Pure-Python unit tests.**  Argument serialization, eval-expression
  construction, stdin/env building, and error handling are exercised
  without invoking Octave.  Subprocess I/O is either mocked
  (:class:`~unittest.mock.patch`) or driven synthetically so these
  tests run in milliseconds and require no external binary.

* **Live-Octave integration tests.**  End-to-end tests exercise the
  *actual* Octave process — script mode, function mode, resource
  limits, output overflow, stdin entries, and process-group reaping.
  They are skipped automatically when ``octave`` is not on ``PATH``
  so contributor laptops without Octave installed can still run the
  full suite.

The unit-test layer alone gives us full-file coverage of
:mod:`~generic_grader.runtimes.octave`; the rlimit launcher is
additionally exercised for real in a live subprocess test.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import textwrap
import time
import unittest
from contextlib import ExitStack
from io import BytesIO, StringIO
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from generic_grader.runtimes import octave as octave_mod
from generic_grader.runtimes.base import RuntimeResult
from generic_grader.runtimes.octave import (
    _LAUNCHER,
    FILE_SIZE_LIMIT,
    OCTAVE_EXECUTABLE,
    OctaveNotInstalledError,
    OctaveRuntime,
    OctaveRuntimeError,
    OctaveTimeoutError,
    _build_plot_capture_snippet,
    _decode_returned_values,
    _format_args,
    _format_scalar,
)
from generic_grader.utils.exceptions import LogLimitExceededError
from generic_grader.utils.options import Options


# ---------------------------------------------------------------------------
# _format_scalar
# ---------------------------------------------------------------------------
class TestFormatScalar:
    """Argument serialization has to round-trip through Octave verbatim,
    so we pin the exact output string for each supported type.  Any
    change here is a wire-format break the grader author needs to
    know about."""

    def test_true(self):
        assert _format_scalar(True) == "true"

    def test_false(self):
        assert _format_scalar(False) == "false"

    def test_int(self):
        assert _format_scalar(0) == "0"
        assert _format_scalar(-17) == "-17"

    def test_float_finite(self):
        # ``repr`` is deliberate: it round-trips (Octave parses the
        # same lexical form Python produced).
        assert _format_scalar(3.14) == repr(3.14)

    def test_float_nan(self):
        assert _format_scalar(float("nan")) == "NaN"

    def test_float_pos_inf(self):
        assert _format_scalar(math.inf) == "Inf"

    def test_float_neg_inf(self):
        assert _format_scalar(-math.inf) == "-Inf"

    def test_str_simple(self):
        assert _format_scalar("hello") == "['hello']"

    def test_str_with_single_quote(self):
        # Octave single-quoted strings escape ' by doubling it.
        assert _format_scalar("it's") == "['it''s']"

    def test_str_empty(self):
        # ``[]`` would be a double, not a char.
        assert _format_scalar("") == "['']"

    def test_str_with_newline(self):
        # A raw newline would end the statement inside the quoted string.
        assert _format_scalar("a\nb") == "['a', char(10), 'b']"

    def test_str_with_carriage_return(self):
        assert _format_scalar("a\rb") == "['a', char(13), 'b']"

    def test_str_only_newlines_has_no_empty_pieces(self):
        assert _format_scalar("\n") == "[char(10)]"
        assert _format_scalar("a\n\nb\n") == "['a', char(10), char(10), 'b', char(10)]"

    def test_str_with_newline_and_single_quote(self):
        assert _format_scalar("it's\n") == "['it''s', char(10)]"

    def test_unsupported_type_raises_typeerror(self):
        # Dicts, tuples, numpy arrays, etc. are intentionally left out —
        # supporting them requires an Octave cell/struct construction
        # story we haven't scoped yet.  Lists ARE supported (see the
        # list tests below).
        with pytest.raises(TypeError, match="Cannot serialize"):
            _format_scalar({"a": 1})
        with pytest.raises(TypeError, match="Cannot serialize"):
            _format_scalar((1, 2))

    def test_bool_is_not_treated_as_int(self):
        """``bool`` subclasses ``int``; the mapping uses ``type(...)``
        precisely to keep ``True → 'true'`` instead of ``'1'``.  This
        test locks that in."""
        assert _format_scalar(True) == "true"
        assert _format_scalar(False) == "false"


# ---------------------------------------------------------------------------
# _format_scalar — list arguments
# ---------------------------------------------------------------------------
class TestFormatScalarList:
    """A flat list of numbers/bools becomes an Octave row vector, a list
    of equal-length lists becomes a matrix.  Anything else (ragged rows,
    deeper nesting, strings) is a TypeError — cell arrays are out of
    scope for this release."""

    def test_empty_list(self):
        assert _format_scalar([]) == "[]"

    def test_flat_int_list_becomes_row_vector(self):
        assert _format_scalar([10, 12]) == "[10, 12]"

    def test_flat_float_list(self):
        assert _format_scalar([1.5, -2.0]) == f"[{1.5!r}, {-2.0!r}]"

    def test_flat_bool_list_keeps_exact_types(self):
        # ``True`` stays ``true``, not ``1`` — the exact-type rule
        # applies inside lists too.
        assert _format_scalar([True, False, 3]) == "[true, false, 3]"

    def test_list_of_lists_becomes_matrix(self):
        assert _format_scalar([[1, 2], [3, 4]]) == "[1, 2; 3, 4]"

    def test_column_vector(self):
        # A column vector is a list of equal-length singletons.
        assert _format_scalar([[1], [2]]) == "[1; 2]"

    def test_ragged_rows_raise_typeerror(self):
        with pytest.raises(TypeError, match="Cannot serialize"):
            _format_scalar([[1, 2], [3]])

    def test_deeply_nested_list_raises_typeerror(self):
        with pytest.raises(TypeError, match="Cannot serialize"):
            _format_scalar([[[1]]])

    def test_strings_inside_list_raise_typeerror(self):
        # Strings would need cell arrays in Octave — out of scope.
        with pytest.raises(TypeError, match="Cannot serialize"):
            _format_scalar(["a", "b"])
        with pytest.raises(TypeError, match="Cannot serialize"):
            _format_scalar([["a"]])

    def test_list_inside_format_args(self):
        # The list path must be reachable through the normal call
        # serialization entry point, not just _format_scalar directly.
        assert _format_args(([10, 12],), {}) == "([10, 12])"

    def test_list_as_kwarg_value(self):
        assert _format_args((), {"widths": [1, 2]}) == "(['widths'], [1, 2])"


# ---------------------------------------------------------------------------
# _format_args
# ---------------------------------------------------------------------------
class TestFormatArgs:
    def test_empty(self):
        assert _format_args((), {}) == ""

    def test_positional_only(self):
        assert _format_args((1, 2), {}) == "(1, 2)"

    def test_kwargs_only(self):
        # MATLAB / Octave convention: trailing ('key', value) pairs.
        assert _format_args((), {"width": 10}) == "(['width'], 10)"

    def test_mixed(self):
        assert (
            _format_args((1.5, "hi"), {"color": "red"})
            == "(1.5, ['hi'], ['color'], ['red'])"
        )

    def test_kwargs_stringify_key(self):
        """Keys are coerced to strings before serialization so tests
        can pass symbols/enums as keyword names without special
        handling."""
        result = _format_args((), {123: "v"})
        assert result == "(['123'], ['v'])"


# ---------------------------------------------------------------------------
# resolve
# ---------------------------------------------------------------------------
class TestResolve:
    def test_returns_absolute_path_when_file_exists(self, fix_syspath):
        (fix_syspath / "student.m").write_text("disp('hi')\n")
        runtime = OctaveRuntime()
        tc = unittest.TestCase()
        tc.runTest = lambda: None  # type: ignore[method-assign]

        options = Options(
            language="octave",
            obj_name="student",
            sub_module="student",
            ref_module="student",
            weight=1,
        )
        handle = runtime.resolve(tc, options, "student")
        assert os.path.isabs(handle)
        assert handle.endswith("student.m")

    def test_missing_file_fails_the_test_case(self, fix_syspath):
        runtime = OctaveRuntime()
        # ``test.fail`` raises ``AssertionError`` inside a
        # ``TestCase`` — capture and inspect that.
        tc = unittest.TestCase()
        tc.runTest = lambda: None  # type: ignore[method-assign]

        options = Options(
            language="octave",
            obj_name="missing",
            sub_module="missing",
            ref_module="missing",
            weight=1,
        )
        # The runtime swaps ``failureException`` to ``FileNotFoundError``
        # before calling ``test.fail``, so that is exactly what pytest
        # sees bubble out here.
        with pytest.raises(FileNotFoundError) as excinfo:
            runtime.resolve(tc, options, "missing")
        msg = str(excinfo.value)
        assert "Unable to load `missing.m`" in msg
        assert "level of your submission" in msg
        assert tc.failureException is FileNotFoundError

    def test_invalid_module_name_is_rejected(self, fix_syspath):
        """Non-identifier stems are grader misconfiguration: ValueError,
        not a student-facing ``test.fail``."""
        tc = unittest.TestCase()
        tc.runTest = lambda: None  # type: ignore[method-assign]
        options = Options(language="octave", weight=1)

        for bad in ("foo; system('x')", "my main", "1main", "tests.reference"):
            with pytest.raises(ValueError, match="valid identifier"):
                OctaveRuntime().resolve(tc, options, bad)


# ---------------------------------------------------------------------------
# _build_eval_expression
# ---------------------------------------------------------------------------
class TestBuildEvalExpression:
    def _opts(self, **overrides):
        base = {
            "language": "octave",
            "obj_name": "main",
            "sub_module": "main",
            "ref_module": "main",
            "weight": 1,
        }
        base.update(overrides)
        return Options(**base)

    def test_script_mode_uses_stem(self):
        """No args, no kwargs → script mode → invoke the file's
        actual stem, not ``obj_name``."""
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="main"), stem="ref_main"
        )
        assert "ref_main;" in expr
        assert "main(" not in expr

    def test_function_mode_with_positional_args(self):
        """Without a sidecar, function mode emits the plain call —
        used by internal callers / tests that don't need to capture
        the return value."""
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="greet", args=("world",)),
            stem="greet",
        )
        assert "greet(['world']);" in expr
        # No sidecar path passed → no jsonencode wiring.
        assert "jsonencode" not in expr

    def test_function_mode_with_kwargs(self):
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="plot_it", kwargs={"width": 3}),
            stem="plot_it",
        )
        assert "plot_it(['width'], 3);" in expr

    def test_function_mode_with_source_path_loads_the_script_first(self):
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="helper", args=(1,)),
            stem="sub",
            source_path="/t/it's/sub.m",
        )
        assert "source('/t/it''s/sub.m');" in expr
        assert expr.index("source(") < expr.index("helper(1);")

    def test_expression_has_try_catch_wrapper(self):
        """Uncaught Octave errors must surface as a nonzero exit
        code with the message on stderr.  Confirm the wrapper
        emits both."""
        expr = OctaveRuntime._build_eval_expression(self._opts(), stem="main")
        assert "try" in expr
        assert "addpath" not in expr
        assert "fprintf(stderr" in expr
        assert "exit(1)" in expr
        assert "exit(0)" in expr

    def test_function_mode_with_sidecar_wires_jsonencode(self):
        """When a sidecar path is passed we inject the capture harness:
        introspect ``nargout``, gather results into a cell, and
        ``jsonencode`` them to the file the parent can read after
        Octave exits."""
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="foo", args=(2,)),
            stem="foo",
            sidecar_path="/tmp/gg_octave_return_abc.json",
        )
        # The introspection line is there …
        assert "nargout('foo')" in expr
        # … varargout is treated as one output …
        assert "gg_nout__ < 0" in expr
        # … the call happens …
        assert "foo(2)" in expr
        # … and the JSON write goes to the exact path we passed.
        assert "'/tmp/gg_octave_return_abc.json'" in expr
        # … with each value's recursive type description alongside it, and
        # NaN/Inf kept as numbers rather than null.
        assert "function gg_d__ = gg_describe__" in expr
        assert "gg_widen__" in expr
        assert "jsonencode(struct('values'" in expr
        assert "'types'" in expr
        assert "'ConvertInfAndNaN', false" in expr

    def test_sidecar_path_with_single_quote_is_escaped(self):
        """Octave single-quoted strings escape ``'`` by doubling it.
        A path containing a single quote (rare but possible in
        ``TMPDIR``) must not break the injected expression.  Requires
        function-mode (some ``args``) so the sidecar wiring is emitted."""
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="foo", args=(1,)),
            stem="foo",
            sidecar_path="/weird/it's/path.json",
        )
        assert "'/weird/it''s/path.json'" in expr

    def test_script_mode_ignores_sidecar(self):
        """Script mode has no single return value; even if a caller
        passes a sidecar path we don't emit the capture wiring."""
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="main"),
            stem="main",
            sidecar_path="/tmp/unused.json",
        )
        assert "jsonencode" not in expr
        assert "nargout" not in expr
        assert "gg_describe__" not in expr

    def test_plot_sidecar_injects_capture_and_toolkit(self):
        """When a plot sidecar path is supplied we prepend the
        headless-friendly ``graphics_toolkit`` header and append the
        capture snippet — both are gated on the presence of the path,
        so callers that don't need plot artifacts (older internal use)
        stay minimal."""
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="main"),
            stem="main",
            plot_sidecar_path="/tmp/gg_plot.json",
        )
        assert "graphics_toolkit('gnuplot')" in expr
        assert "DefaultFigureVisible" in expr
        assert "gg_plot_payload__" in expr
        assert "'/tmp/gg_plot.json'" in expr

    def test_plot_sidecar_off_by_default(self):
        """Without a plot sidecar path the toolkit header and capture
        snippet are suppressed — protecting the older callers /
        internal-use expressions that only want the return-value
        harness."""
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="main"),
            stem="main",
        )
        assert "graphics_toolkit" not in expr
        assert "gg_plot_payload__" not in expr

    def test_plot_sidecar_path_with_single_quote_is_escaped(self):
        """Same doubled-quote escape rule the return-value sidecar
        uses — a path containing a single quote still parses inside
        the injected fopen call."""
        expr = OctaveRuntime._build_eval_expression(
            self._opts(obj_name="main"),
            stem="main",
            plot_sidecar_path="/weird/it's/plot.json",
        )
        assert "'/weird/it''s/plot.json'" in expr


# ---------------------------------------------------------------------------
# _build_plot_capture_snippet
# ---------------------------------------------------------------------------
class TestBuildPlotCaptureSnippet:
    """Focused checks on the plot-capture Octave snippet.

    We don't try to fully mock Octave semantics here — the
    live-Octave integration tests below (and the plot-test end-to-end
    module in ``tests/image/``) do that.  These unit tests just
    confirm the snippet's shape so a regression in the string
    template is caught before it reaches an Octave subprocess.
    """

    def test_snippet_writes_to_provided_path(self):
        snippet = _build_plot_capture_snippet("/tmp/plot.json")
        assert "'/tmp/plot.json'" in snippet
        assert "jsonencode(gg_plot_payload__)" in snippet

    def test_snippet_skips_legend_axes(self):
        """Legend axes carry ``tag == 'legend'`` in Octave; the snippet
        must skip them so the primary drawing axes are the ones
        captured."""
        snippet = _build_plot_capture_snippet("/tmp/plot.json")
        assert "strcmp(get(gg_plot_ax__, 'tag'), 'legend')" in snippet

    def test_snippet_gathers_line_arrays(self):
        snippet = _build_plot_capture_snippet("/tmp/plot.json")
        assert "findobj(gg_plot_ax__, 'Type', 'line')" in snippet
        assert "get(gg_plot_lines__(gg_plot_li__), 'xdata')" in snippet
        assert "get(gg_plot_lines__(gg_plot_li__), 'ydata')" in snippet
        assert "get(gg_plot_lines__(gg_plot_li__), 'color')" in snippet

    def test_snippet_wraps_capture_in_try_catch(self):
        """A malformed figure must not fail an otherwise-passing run;
        the snippet's own ``try/catch`` swallows errors so the outer
        wrapper stays authoritative."""
        snippet = _build_plot_capture_snippet("/tmp/plot.json")
        assert snippet.strip().startswith("try")
        assert "end_try_catch" in snippet


# ---------------------------------------------------------------------------
# _read_plot_sidecar
# ---------------------------------------------------------------------------
class TestReadPlotSidecar:
    def test_missing_file_returns_none(self, tmp_path):
        assert OctaveRuntime._read_plot_sidecar(str(tmp_path / "nope.json")) is None

    def test_empty_file_returns_none(self, tmp_path):
        p = tmp_path / "empty.json"
        p.write_text("")
        assert OctaveRuntime._read_plot_sidecar(str(p)) is None

    def test_whitespace_only_returns_none(self, tmp_path):
        p = tmp_path / "ws.json"
        p.write_text("   \n\t  ")
        assert OctaveRuntime._read_plot_sidecar(str(p)) is None

    def test_valid_json_returns_decoded_payload(self, tmp_path):
        p = tmp_path / "good.json"
        p.write_text('{"figures": [{"axes": []}]}')
        payload = OctaveRuntime._read_plot_sidecar(str(p))
        assert payload == {"figures": [{"axes": []}]}


# ---------------------------------------------------------------------------
# _decode_returned_values
# ---------------------------------------------------------------------------
class TestDecodeReturnedValues:
    """Unit tests for the top-level decoder that unwraps the sidecar
    by ``nargout`` — zero → ``None``, one → bare value, two or more →
    tuple."""

    def test_single_element_unwrapped(self):
        result = _decode_returned_values(_typed((42, (1, 1), "double")))
        assert result == 42
        # And it is not a 1-tuple.
        assert not isinstance(result, tuple)

    def test_accepts_raw_json_text(self):
        text = '{"values":[10],"types":[{"class":"double","size":[1,1]}]}'
        assert _decode_returned_values(text) == 10

    def test_bytes_payload(self):
        """Reading the sidecar as bytes must decode identically to
        reading as text."""
        data = b'{"values":[10],"types":[{"class":"double","size":[1,1]}]}'
        assert _decode_returned_values(data) == 10

    @pytest.mark.parametrize("payload", ["42", "[1, 2]", "[]"])
    def test_non_object_payload_raises_valueerror(self, payload):
        with pytest.raises(ValueError, match="must be a JSON object"):
            _decode_returned_values(payload)


def _d(size, cls, items=None):
    """One value's type descriptor, as the Octave harness writes it."""
    desc = {"class": cls, "size": list(size)}
    if items is not None:
        desc["items"] = items
    return desc


def _typed(*values):
    """Build the sidecar from (value, size, class[, items]) tuples."""
    return {"values": [v[0] for v in values], "types": [_d(*v[1:]) for v in values]}


class TestDecodeTypedPayload:
    """The sidecar carries each value's Octave size and class, which
    ``jsonencode`` alone throws away.  These run without Octave."""

    def test_row_vector_is_1d_float64(self):
        result = _decode_returned_values(_typed(([1, 2, 3], (1, 3), "double")))
        assert result.shape == (3,)
        assert result.dtype == np.float64

    def test_column_vector_keeps_shape(self):
        result = _decode_returned_values(_typed(([1, 2, 3], (3, 1), "double")))
        assert result.shape == (3, 1)

    def test_row_and_column_differ(self):
        row = _decode_returned_values(_typed(([1, 2], (1, 2), "double")))
        col = _decode_returned_values(_typed(([1, 2], (2, 1), "double")))
        assert row.shape != col.shape

    @pytest.mark.parametrize(
        "size, shape",
        [((1, 0), (0,)), ((0, 1), (0, 1)), ((0, 3), (0, 3)), ((3, 0), (3, 0))],
    )
    def test_empty_arrays_keep_shape(self, size, shape):
        result = _decode_returned_values(_typed(([], size, "double")))
        assert result.shape == shape

    def test_matrix_and_3d_shapes_unchanged(self):
        mat = _decode_returned_values(_typed(([[1, 2], [3, 4]], (2, 2), "double")))
        assert mat.shape == (2, 2)
        cube = [[[1, 5], [3, 7]], [[2, 6], [4, 8]]]
        assert _decode_returned_values(_typed((cube, (2, 2, 2), "double"))).shape == (
            2,
            2,
            2,
        )

    def test_double_scalar_is_float_even_when_integral(self):
        result = _decode_returned_values(_typed((5, (1, 1), "double")))
        assert type(result) is float
        assert result == 5.0

    def test_integer_class_scalar_is_int(self):
        result = _decode_returned_values(_typed((5, (1, 1), "int32")))
        assert type(result) is int

    def test_logical_scalar_is_bool(self):
        assert _decode_returned_values(_typed((True, (1, 1), "logical"))) is True

    @pytest.mark.parametrize(
        "cls, dtype",
        [
            ("double", np.float64),
            ("single", np.float32),
            ("int8", np.int8),
            ("uint8", np.uint8),
            ("int32", np.int32),
            ("int64", np.int64),
            ("logical", np.bool_),
        ],
    )
    def test_array_dtype_follows_octave_class(self, cls, dtype):
        values = [True, False] if cls == "logical" else [1, 2]
        result = _decode_returned_values(_typed((values, (1, 2), cls)))
        assert result.dtype == dtype

    def test_integral_and_fractional_doubles_share_a_dtype(self):
        """A reference returning [2 4] and a student returning
        [2.0000001 4] must both be float64 so tolerance applies."""
        ref = _decode_returned_values(_typed(([2, 4], (1, 2), "double")))
        stu = _decode_returned_values(_typed(([2.0000001, 4], (1, 2), "double")))
        assert ref.dtype == stu.dtype

    def test_nan_and_inf_survive_the_json_text(self):
        text = (
            '{"values":[[1,NaN,-Infinity]],"types":[{"class":"double","size":[1,3]}]}'
        )
        result = _decode_returned_values(text)
        assert result.dtype == np.float64
        assert math.isnan(result[1])
        assert result[2] == -math.inf

    def test_nan_scalar(self):
        text = '{"values":[NaN],"types":[{"class":"double","size":[1,1]}]}'
        assert math.isnan(_decode_returned_values(text))

    def test_char_row_is_str(self):
        assert _decode_returned_values(_typed(("abc", (1, 3), "char"))) == "abc"

    def test_char_matrix_is_list_of_rows(self):
        result = _decode_returned_values(_typed((["ab", "cd"], (2, 2), "char")))
        assert result == ["ab", "cd"]

    def test_cell_row_keeps_mixed_types(self):
        items = [_d((1, 1), "double"), _d((1, 1), "char")]
        result = _decode_returned_values(_typed(([1, "a"], (1, 2), "cell", items)))
        assert result == [1.0, "a"]
        assert type(result[0]) is float

    def test_cell_column_is_nested(self):
        items = [_d((1, 1), "double"), _d((1, 1), "char")]
        result = _decode_returned_values(_typed(([1, "a"], (2, 1), "cell", items)))
        assert result == [[1.0], ["a"]]

    def test_cell_matrix_is_rebuilt_from_column_major(self):
        """``jsonencode({1,2;3,4})`` is ``[1,3,2,4]``."""
        items = [_d((1, 1), "double")] * 4
        result = _decode_returned_values(_typed(([1, 3, 2, 4], (2, 2), "cell", items)))
        assert result == [[1.0, 2.0], [3.0, 4.0]]

    def test_empty_cell_is_empty_list(self):
        assert _decode_returned_values(_typed(([], (0, 0), "cell", []))) == []

    def test_array_inside_cell_keeps_shape_and_dtype(self):
        items = [_d((2, 1), "int32")]
        result = _decode_returned_values(_typed(([[1, 2]], (1, 1), "cell", items)))
        assert result[0].dtype == np.int32
        assert result[0].shape == (2, 1)

    def test_scalar_inside_cell_uses_its_class(self):
        items = [_d((1, 1), "int32"), _d((1, 1), "logical")]
        result = _decode_returned_values(_typed(([5, True], (1, 2), "cell", items)))
        assert type(result[0]) is int
        assert result[1] is True

    def test_nested_cell_is_a_list_but_matrix_is_an_array(self):
        """``{[2 3], {2, 3}}`` encodes both elements as ``[2,3]``."""
        items = [
            _d((1, 2), "double"),
            _d((1, 2), "cell", [_d((1, 1), "double")] * 2),
        ]
        result = _decode_returned_values(
            _typed(([[2, 3], [2, 3]], (1, 2), "cell", items))
        )
        assert isinstance(result[0], np.ndarray)
        assert result[1] == [2.0, 3.0]

    def test_cell_nested_three_deep(self):
        inner = _d((1, 1), "cell", [_d((1, 1), "char")])
        outer = _d((1, 1), "cell", [inner])
        result = _decode_returned_values(_typed(([[["x"]]], (1, 1), "cell", [outer])))
        assert result == [[["x"]]]

    def test_cell_descriptor_item_count_mismatch_raises_valueerror(self):
        bad = _typed(([1, 2], (1, 2), "cell", [_d((1, 1), "double")]))
        with pytest.raises(ValueError):
            _decode_returned_values(bad)

    def test_struct_values_decode_to_floats(self):
        result = _decode_returned_values(_typed(({"a": 1, "b": "x"}, (1, 1), "struct")))
        assert result == {"a": 1.0, "b": "x"}
        assert type(result["a"]) is float

    def test_struct_fields_decode_by_json_type(self):
        fields = {"v": [1, 2], "t": [True, False], "m": ["x", 1], "s": {"n": 1}}
        result = _decode_returned_values(_typed((fields, (1, 1), "struct")))
        assert result["v"].dtype == np.float64
        assert result["t"].dtype == np.bool_
        assert result["m"] == ["x", 1.0]
        assert result["s"] == {"n": 1.0}

    def test_multiple_values_become_tuple(self):
        result = _decode_returned_values(
            _typed((1, (1, 1), "double"), ([1, 2], (2, 1), "double"))
        )
        assert isinstance(result, tuple)
        assert result[0] == 1.0
        assert result[1].shape == (2, 1)

    def test_no_values_is_none(self):
        assert _decode_returned_values({"values": [], "types": []}) is None

    def test_missing_key_raises_valueerror(self):
        with pytest.raises(ValueError, match="types"):
            _decode_returned_values({"values": []})

    def test_length_mismatch_raises_valueerror(self):
        bad = {"values": [1], "types": []}
        with pytest.raises(ValueError, match="same length"):
            _decode_returned_values(bad)

    def test_unknown_class_falls_back_to_plain_decoding(self):
        assert _decode_returned_values(_typed((7, (1, 1), "weird"))) == 7


# ---------------------------------------------------------------------------
# _read_sidecar
# ---------------------------------------------------------------------------
class TestReadSidecar:
    def test_none_path_returns_none(self):
        assert OctaveRuntime._read_sidecar(None) is None

    def test_missing_file_returns_none(self, tmp_path):
        """If Octave never got to the write — e.g. it crashed before
        the ``jsonencode`` line — we treat the return value as
        absent rather than surfacing a filesystem error."""
        missing = tmp_path / "does-not-exist.json"
        assert OctaveRuntime._read_sidecar(str(missing)) is None

    def test_empty_file_returns_none(self, tmp_path):
        empty = tmp_path / "empty.json"
        empty.write_text("")
        assert OctaveRuntime._read_sidecar(str(empty)) is None

    def test_whitespace_only_returns_none(self, tmp_path):
        blank = tmp_path / "blank.json"
        blank.write_text("   \n\t")
        assert OctaveRuntime._read_sidecar(str(blank)) is None

    def test_valid_payload_decoded(self, tmp_path):
        sidecar = tmp_path / "ok.json"
        sidecar.write_text('{"values":[7],"types":[{"class":"double","size":[1,1]}]}')
        assert OctaveRuntime._read_sidecar(str(sidecar)) == 7

    def test_malformed_json_raises_octave_runtime_error(self, tmp_path):
        """A corrupt sidecar (e.g. Octave printed something on the
        wrong stream) should surface as an :class:`OctaveRuntimeError`
        so ``__User__.call_obj`` renders it like any other Octave
        error — not as a bare :class:`json.JSONDecodeError`."""
        bad = tmp_path / "bad.json"
        bad.write_text("{not-json")
        with pytest.raises(OctaveRuntimeError) as excinfo:
            OctaveRuntime._read_sidecar(str(bad))
        assert "decode" in str(excinfo.value).lower()

    def test_non_array_payload_raises_octave_runtime_error(self, tmp_path):
        """``_decode_returned_values`` rejects non-arrays with
        :class:`ValueError`; ``_read_sidecar`` must translate that
        into the language-appropriate runtime error."""
        bad = tmp_path / "bad.json"
        bad.write_text('"scalar string, not an array"')
        with pytest.raises(OctaveRuntimeError):
            OctaveRuntime._read_sidecar(str(bad))

    def test_wrongly_typed_value_raises_octave_runtime_error(self, tmp_path):
        """A value that cannot become its declared class (here a dict
        declared ``double``) is a TypeError inside numpy/float; it must
        still surface as an OctaveRuntimeError."""
        bad = tmp_path / "bad.json"
        bad.write_text('{"values":[{"a":1}],"types":[{"class":"double","size":[1,1]}]}')
        with pytest.raises(OctaveRuntimeError):
            OctaveRuntime._read_sidecar(str(bad))

    @pytest.mark.parametrize(
        "payload",
        [
            '{"values":[1],"types":[{"size":[1,1]}]}',
            '{"values":[[1]],"types":[{"class":"cell","size":[1,1]}]}',
            '{"values":[1],"types":["double"]}',
        ],
    )
    def test_malformed_descriptor_raises_octave_runtime_error(self, tmp_path, payload):
        """A descriptor missing a key, a cell without items, or a bare
        string must not escape as KeyError/TypeError."""
        bad = tmp_path / "bad.json"
        bad.write_text(payload)
        with pytest.raises(OctaveRuntimeError):
            OctaveRuntime._read_sidecar(str(bad))


# ---------------------------------------------------------------------------
# _build_stdin
# ---------------------------------------------------------------------------
class TestBuildStdin:
    def test_empty_iterator_returns_empty_bytes(self):
        assert OctaveRuntime._build_stdin(iter([])) == b""

    def test_entries_are_newline_terminated(self):
        result = OctaveRuntime._build_stdin(iter(["a", "b", "c"]))
        assert result == b"a\nb\nc\n"

    def test_entries_are_stringified(self):
        """Test authors may pass numeric ``entries`` because the
        Python runtime accepts anything ``str()``-able — Octave's
        stdin has to too, for symmetry."""
        result = OctaveRuntime._build_stdin(iter([1, 2.5, True]))
        assert result == b"1\n2.5\nTrue\n"


# ---------------------------------------------------------------------------
# _safe_env
# ---------------------------------------------------------------------------
class TestSafeEnv:
    def test_only_whitelisted_keys_forwarded(self, monkeypatch):
        # Poison the parent environment with a secret.
        monkeypatch.setenv("SECRET_TOKEN", "please-do-not-leak")
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        env = OctaveRuntime._safe_env()
        assert "SECRET_TOKEN" not in env
        assert env["PATH"] == "/usr/bin:/bin"

    def test_library_path_forwarded_for_nonstandard_installs(self, monkeypatch):
        monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/octave/lib")
        assert OctaveRuntime._safe_env()["LD_LIBRARY_PATH"] == "/opt/octave/lib"

    def test_octave_histfile_pinned_to_devnull(self):
        env = OctaveRuntime._safe_env()
        assert env["OCTAVE_HISTFILE"] == "/dev/null"

    def test_blas_threads_pinned_to_one(self):
        env = OctaveRuntime._safe_env()
        assert env["OPENBLAS_NUM_THREADS"] == "1"
        assert env["OMP_NUM_THREADS"] == "1"


# ---------------------------------------------------------------------------
# _tee_to_log
# ---------------------------------------------------------------------------
class TestTeeToLog:
    def test_writes_utf8_text(self):
        log = StringIO()
        OctaveRuntime._tee_to_log(b"hi there\n", log)
        assert log.getvalue() == "hi there\n"

    def test_replacement_on_invalid_utf8(self):
        log = StringIO()
        OctaveRuntime._tee_to_log(b"\xff\xfe", log)
        # No exception; U+FFFD replacement in output.
        assert "\ufffd" in log.getvalue()

    def test_empty_bytes_is_noop(self):
        log = StringIO()
        OctaveRuntime._tee_to_log(b"", log)
        assert log.getvalue() == ""


# ---------------------------------------------------------------------------
# _LAUNCHER
# ---------------------------------------------------------------------------
class TestLauncher:
    """The ``preexec_fn`` replacement: a stdlib-only Python script
    that applies the four rlimits and ``exec``s Octave in the same
    process (so ``proc.pid`` stays Octave's pid)."""

    def test_launcher_applies_limits_then_execs(self):
        """Run the real launcher: the exec'd child reports the rlimits
        it inherited, proving both the ``setrlimit`` calls and the
        ``os.execv`` hand-off work."""
        probe = (
            "import resource;"
            "print(resource.getrlimit(resource.RLIMIT_AS)[0]);"
            "print(resource.getrlimit(resource.RLIMIT_CPU)[0]);"
            "print(resource.getrlimit(resource.RLIMIT_FSIZE)[0]);"
            "print(resource.getrlimit(resource.RLIMIT_NOFILE)[0])"
        )
        mem = 2 * 1024**3
        cpu = 30
        argv = [
            sys.executable,
            "-I",
            "-c",
            _LAUNCHER,
            str(mem),
            str(cpu),
            sys.executable,
            "-c",
            probe,
        ]
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=60, check=False
        )
        assert proc.returncode == 0, proc.stderr
        as_bytes, cpu_secs, fsize, nofile = (int(line) for line in proc.stdout.split())
        assert as_bytes == mem
        assert cpu_secs == cpu
        assert fsize == FILE_SIZE_LIMIT
        assert nofile == 256


# ---------------------------------------------------------------------------
# run() — subprocess mocked
# ---------------------------------------------------------------------------
class TestRunMocked:
    """Drive ``OctaveRuntime.run`` with a mocked ``subprocess.Popen``
    so we can exercise every branch of the process-management logic
    without needing GNU Octave installed."""

    def _opts(self, **overrides):
        base = {
            "language": "octave",
            "obj_name": "main",
            "sub_module": "main",
            "ref_module": "main",
            "weight": 1,
        }
        base.update(overrides)
        return Options(**base)

    def _resolve(self, tmp_path, name="main"):
        (tmp_path / f"{name}.m").write_text("disp('placeholder')\n")
        return str(tmp_path / f"{name}.m")

    def _mock_proc(self, out=b"", err=b"", rc=0):
        """Patch ``Popen``/``TemporaryFile``/``which``.

        Returns ``(stack, fake_proc, mock_popen)``; enter ``stack``
        as a context manager around the ``run`` call.  ``killpg`` is
        patched by default because ``run`` reaps the group on every
        exit path; tests that assert on it re-patch on top.
        """
        fake_proc = MagicMock()
        fake_proc.pid = 1234
        fake_proc.communicate.return_value = (None, None)
        fake_proc.returncode = rc
        stack = ExitStack()
        stack.enter_context(
            patch(
                "generic_grader.runtimes.octave.tempfile.TemporaryFile",
                side_effect=[BytesIO(out), BytesIO(err)],
            )
        )
        mock_popen = stack.enter_context(
            patch(
                "generic_grader.runtimes.octave.subprocess.Popen",
                return_value=fake_proc,
            )
        )
        stack.enter_context(
            patch(
                "generic_grader.runtimes.octave.shutil.which",
                return_value="/usr/bin/octave",
            )
        )
        stack.enter_context(patch("generic_grader.runtimes.octave.os.killpg"))
        return stack, fake_proc, mock_popen

    def test_success_writes_stdout_to_log(self, fix_syspath):
        handle = self._resolve(fix_syspath)
        options = self._opts()
        log = StringIO()

        stack, _fake_proc, mock_popen = self._mock_proc(out=b"hello\n")
        with stack:
            result = OctaveRuntime().run(options, handle, log, iter([]))

        assert isinstance(result, RuntimeResult)
        assert result.returned_values is None
        assert log.getvalue() == "hello\n"

        # Popen was called with the launcher argv shape we promised.
        argv = mock_popen.call_args.args[0]
        assert argv[0] == sys.executable
        assert argv[1:3] == ["-I", "-c"]
        assert argv[3] == _LAUNCHER
        assert argv[6] == "/usr/bin/octave"
        assert "--no-gui" in argv
        assert "--norc" in argv
        assert "--no-init-file" in argv
        assert "--quiet" in argv
        assert argv[-2] == "--eval"

        # No preexec_fn; limits come from the launcher, output from
        # TemporaryFile redirection instead of PIPEs.
        kwargs = mock_popen.call_args.kwargs
        assert "preexec_fn" not in kwargs
        assert kwargs["start_new_session"] is True
        assert kwargs["stdin"] is subprocess.PIPE
        assert kwargs["stdout"] is not None
        assert kwargs["stderr"] is not None

    def test_run_builds_launcher_argv_from_options(self, fix_syspath):
        """The launcher receives ``mem_bytes`` and ``cpu_seconds``
        derived from ``Options`` before the Octave argv."""
        handle = self._resolve(fix_syspath)
        options = self._opts(memory_limit_GB=2.0, time_limit=7)
        stack, _fake_proc, mock_popen = self._mock_proc()
        with stack:
            OctaveRuntime().run(options, handle, StringIO(), iter([]))

        argv = mock_popen.call_args.args[0]
        assert argv[4] == str(2 * 1024**3)
        assert argv[5] == "8"  # int(time_limit) + 1

    def test_zero_memory_clamped_to_one_byte(self, fix_syspath):
        """A misconfigured test with ``memory_limit_GB=0`` must not
        pass ``0`` to ``RLIMIT_AS`` — the kernel would kill Octave
        before it starts.  The clamp to 1 byte still fails the run
        (Octave can't allocate) but cleanly."""
        handle = self._resolve(fix_syspath)
        options = self._opts(memory_limit_GB=0.0)
        stack, _fake_proc, mock_popen = self._mock_proc()
        with stack:
            OctaveRuntime().run(options, handle, StringIO(), iter([]))

        argv = mock_popen.call_args.args[0]
        assert argv[4] == "1"

    def test_win32_refused(self, fix_syspath):
        """The launcher mechanism is POSIX-only; keep the refusal."""
        handle = self._resolve(fix_syspath)
        options = self._opts()
        with (
            patch("generic_grader.runtimes.octave.sys.platform", "win32"),
            patch(
                "generic_grader.runtimes.octave.shutil.which",
                return_value="/usr/bin/octave",
            ),
            pytest.raises(OctaveNotInstalledError, match="POSIX"),
        ):
            OctaveRuntime().run(options, handle, StringIO(), iter([]))

    def test_nonzero_exit_raises_octave_runtime_error(self, fix_syspath):
        handle = self._resolve(fix_syspath)
        options = self._opts()
        log = StringIO()

        stack, _fake_proc, _ = self._mock_proc(
            out=b"partial output\n",
            err=b"error: undefined variable 'xyz'\n",
            rc=1,
        )
        with stack, pytest.raises(OctaveRuntimeError) as excinfo:
            OctaveRuntime().run(options, handle, log, iter([]))

        # Partial stdout still made it into the log.
        assert "partial output" in log.getvalue()
        # Stderr is attached for the student-facing hint.
        assert "undefined variable 'xyz'" in excinfo.value.stderr

    def test_output_overflow_raises_too_much_output(self, fix_syspath, monkeypatch):
        """A capture file at/over ``FILE_SIZE_LIMIT`` means the child
        hit the rlimit (Octave swallows SIGXFSZ and truncates), so
        overflow is detected by size, not by signal."""
        monkeypatch.setattr(octave_mod, "FILE_SIZE_LIMIT", 4)
        handle = self._resolve(fix_syspath)
        options = self._opts()
        log = StringIO()

        stack, _fake_proc, _ = self._mock_proc(out=b"12345")
        with stack, pytest.raises(OctaveRuntimeError, match="too much output"):
            OctaveRuntime().run(options, handle, log, iter([]))

        # The oversized capture is not dumped into the log.
        assert log.getvalue() == ""

    def test_timeout_kills_process_group_and_raises(self, fix_syspath):
        handle = self._resolve(fix_syspath)
        options = self._opts(time_limit=1)
        log = StringIO()

        stack, fake_proc, _ = self._mock_proc(out=b"partial\n")
        fake_proc.pid = 12345
        fake_proc.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd="octave", timeout=1),
        ]

        with (
            stack,
            patch("generic_grader.runtimes.octave.os.killpg") as mock_killpg,
            pytest.raises(OctaveTimeoutError, match="took longer than"),
        ):
            OctaveRuntime().run(options, handle, log, iter([]))

        # Process group was killed with SIGKILL, targeting the child pid.
        mock_killpg.assert_called_once()
        assert mock_killpg.call_args.args[0] == 12345

        # Partial stdout still made it into the log for the student.
        assert "partial" in log.getvalue()

    def test_timeout_output_overflow_raises_too_much_output(
        self, fix_syspath, monkeypatch
    ):
        """Overflow is detected on the timeout path too."""
        monkeypatch.setattr(octave_mod, "FILE_SIZE_LIMIT", 4)
        handle = self._resolve(fix_syspath)
        options = self._opts(time_limit=1)
        log = StringIO()

        stack, fake_proc, _ = self._mock_proc(out=b"12345")
        fake_proc.pid = 99
        fake_proc.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd="octave", timeout=1),
        ]

        with (
            stack,
            patch("generic_grader.runtimes.octave.os.killpg"),
            pytest.raises(OctaveRuntimeError, match="too much output"),
        ):
            OctaveRuntime().run(options, handle, log, iter([]))

    def test_timeout_error_wins_over_log_limit_error(self, fix_syspath):
        """``_tee_to_log`` on the timeout path may raise
        ``LogLimitExceededError``; the timeout error must win."""

        class LimitedLog:
            def write(self, data):
                raise LogLimitExceededError()

        handle = self._resolve(fix_syspath)
        options = self._opts(time_limit=1)

        stack, fake_proc, _ = self._mock_proc(out=b"partial\n")
        fake_proc.pid = 7
        fake_proc.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd="octave", timeout=1),
        ]

        with (
            stack,
            patch("generic_grader.runtimes.octave.os.killpg"),
            pytest.raises(OctaveTimeoutError),
        ):
            OctaveRuntime().run(options, handle, LimitedLog(), iter([]))

    def test_group_reaped_on_normal_exit(self, fix_syspath):
        """Even a clean exit reaps the process group (grandchildren
        from ``system()`` may outlive Octave); ``ProcessLookupError``
        (group already gone) is suppressed."""
        handle = self._resolve(fix_syspath)
        options = self._opts()

        stack, fake_proc, _ = self._mock_proc(out=b"ok\n")
        fake_proc.pid = 555
        with (
            stack,
            patch(
                "generic_grader.runtimes.octave.os.killpg",
                side_effect=ProcessLookupError,
            ) as mock_killpg,
        ):
            OctaveRuntime().run(options, handle, StringIO(), iter([]))

        mock_killpg.assert_called_once()
        assert mock_killpg.call_args.args[0] == 555

    def test_group_reaped_when_run_raises(self, fix_syspath):
        """Any exception escaping ``communicate`` still reaps the
        group on the way out."""
        handle = self._resolve(fix_syspath)
        options = self._opts()

        stack, fake_proc, _ = self._mock_proc()
        fake_proc.pid = 777
        fake_proc.communicate.side_effect = RuntimeError("boom")

        with (
            stack,
            patch("generic_grader.runtimes.octave.os.killpg") as mock_killpg,
            pytest.raises(RuntimeError, match="boom"),
        ):
            OctaveRuntime().run(options, handle, StringIO(), iter([]))

        mock_killpg.assert_called_once()
        assert mock_killpg.call_args.args[0] == 777

    def test_reap_group_never_signals_non_int_pid(self):
        """A non-int ``pid`` (an unconfigured ``MagicMock``) must never reach
        ``os.killpg``: ``killpg(1, sig)`` signals every permitted process."""
        fake_proc = MagicMock()
        with patch("generic_grader.runtimes.octave.os.killpg") as mock_killpg:
            OctaveRuntime._reap_group(fake_proc)

        mock_killpg.assert_not_called()
        fake_proc.wait.assert_called_once()

    def test_octave_not_on_path_raises(self, fix_syspath):
        handle = self._resolve(fix_syspath)
        options = self._opts()
        with (
            patch("generic_grader.runtimes.octave.shutil.which", return_value=None),
            pytest.raises(OctaveNotInstalledError, match="not"),
        ):
            OctaveRuntime().run(options, handle, StringIO(), iter([]))

    def test_popen_filenotfound_race_becomes_not_installed(self, fix_syspath):
        """``which()`` returned a path but ``exec`` raced with a
        concurrent uninstall — we still surface a clean error."""
        handle = self._resolve(fix_syspath)
        options = self._opts()
        with (
            patch(
                "generic_grader.runtimes.octave.shutil.which",
                return_value="/usr/bin/octave",
            ),
            patch(
                "generic_grader.runtimes.octave.subprocess.Popen",
                side_effect=FileNotFoundError("gone"),
            ),
            pytest.raises(OctaveNotInstalledError, match="gone"),
        ):
            OctaveRuntime().run(options, handle, StringIO(), iter([]))

    def test_timeout_wait_expired_still_raises_timeout(self, fix_syspath):
        """If the post-kill ``wait`` also times out, we must still
        raise ``OctaveTimeoutError`` (not crash)."""
        handle = self._resolve(fix_syspath)
        options = self._opts(time_limit=1)
        log = StringIO()

        stack, fake_proc, _ = self._mock_proc()
        fake_proc.pid = 4242
        fake_proc.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd="octave", timeout=1),
        ]
        fake_proc.wait.side_effect = subprocess.TimeoutExpired(cmd="octave", timeout=1)

        with (
            stack,
            patch("generic_grader.runtimes.octave.os.killpg"),
            pytest.raises(OctaveTimeoutError),
        ):
            OctaveRuntime().run(options, handle, log, iter([]))

    def test_stdin_is_piped_from_entries(self, fix_syspath):
        handle = self._resolve(fix_syspath)
        options = self._opts()
        log = StringIO()

        stack, fake_proc, mock_popen = self._mock_proc()
        with stack:
            OctaveRuntime().run(options, handle, log, iter(["42", "3.14"]))

        # The bytes payload of ``communicate`` is our stdin.
        kwargs = fake_proc.communicate.call_args.kwargs
        assert kwargs["input"] == b"42\n3.14\n"
        # Kwargs also passed the wall-clock timeout.
        assert kwargs["timeout"] == options.time_limit
        # And ``cwd`` was the script directory.
        assert mock_popen.call_args.kwargs["cwd"] == str(fix_syspath)

    def test_function_mode_reads_and_deletes_sidecar(self, fix_syspath):
        """With ``args`` set, the runtime allocates a sidecar path,
        threads it into the eval expression, and — after Octave
        ‘exits’ — decodes the file into ``returned_values`` and
        deletes the file.  We simulate Octave writing the sidecar by
        intercepting ``Popen`` and doing the write ourselves in the
        stub's ``communicate``."""
        handle = self._resolve(fix_syspath)
        options = self._opts(args=(2,))
        log = StringIO()

        # Capture the sidecar path so we can (a) write the payload
        # from the stub, and (b) verify the parent unlinked it after
        # ``run`` returned.
        captured_paths = []

        def fake_popen(argv, **kwargs):
            # The sidecar path is embedded in the --eval argument.
            eval_expr = argv[argv.index("--eval") + 1]
            # Extract the path between the first pair of single quotes
            # after ``fopen(``.
            marker = "fopen('"
            start = eval_expr.index(marker) + len(marker)
            end = eval_expr.index("'", start)
            path = eval_expr[start:end]
            # Undo the ``''`` → ``'`` escape.
            path = path.replace("''", "'")
            captured_paths.append(path)
            # Simulate Octave writing the JSON payload before exit.
            with open(path, "w", encoding="utf-8") as sidecar:
                sidecar.write(
                    '{"values":[8],"types":[{"class":"double","size":[1,1]}]}'
                )
            proc = MagicMock()
            proc.communicate.return_value = (b"", b"")
            proc.returncode = 0
            return proc

        with (
            patch(
                "generic_grader.runtimes.octave.subprocess.Popen",
                side_effect=fake_popen,
            ),
            patch(
                "generic_grader.runtimes.octave.shutil.which",
                return_value="/usr/bin/octave",
            ),
            # ``run`` reaps the group on every exit path; the stub's
            # pid is a MagicMock, so the real killpg must never run.
            patch("generic_grader.runtimes.octave.os.killpg"),
        ):
            result = OctaveRuntime().run(options, handle, log, iter([]))

        assert result.returned_values == 8
        # Sidecar path was captured …
        assert len(captured_paths) == 1
        # … and cleaned up by the ``finally`` in ``run``.
        assert not os.path.exists(captured_paths[0])

    def test_function_mode_uses_isolated_directory(self, fix_syspath):
        """Function-mode ``run`` must copy the resolved ``.m`` file
        into a private per-invocation directory renamed to
        ``<obj_name>.m`` and use that directory as the subprocess
        ``cwd``.  This is what makes the ``@reference_test`` swap
        correct for Octave: ref and student files can coexist in the
        submission directory (as ``ref_foo.m`` and ``foo.m``) yet
        each subprocess only ever sees one of them, resolved by
        ``obj_name`` — so Octave's file-stem-based function lookup
        can never pick the wrong one.
        """
        # Write a ref-style handle whose stem differs from obj_name.
        ref_path = fix_syspath / "ref_foo.m"
        ref_path.write_text("function y = foo(x)\n  y = x + 1;\nendfunction\n")
        options = self._opts(
            obj_name="foo", sub_module="foo", ref_module="ref_foo", args=(1,)
        )
        log = StringIO()

        seen_cwd = []
        seen_files = []

        def fake_popen(argv, **kwargs):
            cwd = kwargs["cwd"]
            seen_cwd.append(cwd)
            # Snapshot the isolated directory's contents *while* the
            # subprocess would be running — before the ``finally``
            # cleanup runs — to prove the copy happened.
            seen_files.append(sorted(os.listdir(cwd)))
            # Also simulate Octave writing an empty sidecar so the
            # decode path treats the call as returning nothing.
            eval_expr = argv[argv.index("--eval") + 1]
            marker = "fopen('"
            start = eval_expr.index(marker) + len(marker)
            end = eval_expr.index("'", start)
            path = eval_expr[start:end].replace("''", "'")
            with open(path, "w", encoding="utf-8") as f:
                f.write('{"values":[],"types":[]}')
            proc = MagicMock()
            proc.communicate.return_value = (b"", b"")
            proc.returncode = 0
            return proc

        with (
            patch(
                "generic_grader.runtimes.octave.subprocess.Popen",
                side_effect=fake_popen,
            ),
            patch(
                "generic_grader.runtimes.octave.shutil.which",
                return_value="/usr/bin/octave",
            ),
            # ``run`` reaps the group on every exit path; the stub's
            # pid is a MagicMock, so the real killpg must never run.
            patch("generic_grader.runtimes.octave.os.killpg"),
        ):
            OctaveRuntime().run(options, str(ref_path), log, iter([]))

        assert len(seen_cwd) == 1
        isolated_dir = seen_cwd[0]
        # cwd must be *not* the submission directory — that's the
        # whole point of the copy — and must contain a
        # ``<obj_name>.m`` file whose contents came from ``ref_foo.m``.
        assert isolated_dir != str(fix_syspath)
        assert seen_files[0] == ["foo.m"]
        # The isolated directory should be cleaned up on return.
        assert not os.path.exists(isolated_dir)

    def test_sidecar_cleanup_survives_missing_file(self, fix_syspath):
        """If Octave crashes so hard the sidecar file never gets
        written, ``run`` still tries to unlink it — the resulting
        :class:`FileNotFoundError` must be swallowed so the original
        error is what the caller sees."""
        handle = self._resolve(fix_syspath)
        options = self._opts(args=(1,))
        log = StringIO()

        fake_proc = MagicMock()
        fake_proc.communicate.return_value = (b"", b"boom\n")
        fake_proc.returncode = 1

        # Delete the sidecar out from under ``run`` between its
        # allocation and the ``finally`` cleanup by patching unlink.
        with (
            patch(
                "generic_grader.runtimes.octave.subprocess.Popen",
                return_value=fake_proc,
            ),
            patch(
                "generic_grader.runtimes.octave.shutil.which",
                return_value="/usr/bin/octave",
            ),
            # ``run`` reaps the group on every exit path; the fake's
            # pid is a MagicMock, so the real killpg must never run.
            patch("generic_grader.runtimes.octave.os.killpg"),
            patch(
                "generic_grader.runtimes.octave.os.unlink",
                side_effect=FileNotFoundError,
            ),
            # The primary error — OctaveRuntimeError from nonzero exit
            # — must not be masked by the cleanup exception.
            pytest.raises(OctaveRuntimeError),
        ):
            OctaveRuntime().run(options, handle, log, iter([]))


# ---------------------------------------------------------------------------
# Live-Octave integration
# ---------------------------------------------------------------------------
_HAVE_OCTAVE = shutil.which(OCTAVE_EXECUTABLE) is not None


@pytest.mark.skipif(not _HAVE_OCTAVE, reason="GNU Octave not installed")
class TestOctaveLive:
    """End-to-end tests that actually shell out to GNU Octave.

    These are the ultimate check that our eval expression, env, and
    process management work with a real interpreter.  They are the
    only tests here that require Octave on ``PATH``; the class is
    ``skipif``'d out on contributor machines that lack it."""

    def test_script_mode_runs_and_captures_stdout(self, fix_syspath):
        (fix_syspath / "greet.m").write_text("disp('hello from octave')\n")
        options = Options(
            language="octave",
            obj_name="greet",
            sub_module="greet",
            ref_module="greet",
            weight=1,
        )
        log = StringIO()
        result = OctaveRuntime().run(
            options,
            str(fix_syspath / "greet.m"),
            log,
            iter([]),
        )
        assert isinstance(result, RuntimeResult)
        assert "hello from octave" in log.getvalue()

    def test_function_mode_with_arg(self, fix_syspath):
        (fix_syspath / "square.m").write_text(
            textwrap.dedent(
                """\
                function square(n)
                  fprintf('%d\\n', n * n);
                end
                """
            )
        )
        options = Options(
            language="octave",
            obj_name="square",
            sub_module="square",
            ref_module="square",
            args=(5,),
            weight=1,
        )
        log = StringIO()
        OctaveRuntime().run(
            options,
            str(fix_syspath / "square.m"),
            log,
            iter([]),
        )
        assert "25" in log.getvalue()

    def test_function_mode_captures_scalar_return_value(self, fix_syspath):
        """End-to-end: an Octave function returning a scalar shows up
        as a plain Python ``float`` on ``RuntimeResult.returned_values``
        — which is exactly the shape the
        ``function_return_values_match_reference`` test compares."""
        (fix_syspath / "double_it.m").write_text(
            textwrap.dedent(
                """\
                function y = double_it(x)
                  y = x * 2;
                end
                """
            )
        )
        options = Options(
            language="octave",
            obj_name="double_it",
            sub_module="double_it",
            ref_module="double_it",
            args=(21,),
            weight=1,
        )
        result = OctaveRuntime().run(
            options,
            str(fix_syspath / "double_it.m"),
            StringIO(),
            iter([]),
        )
        # Octave's ``jsonencode`` emits doubles for numeric scalars, so
        # we compare with equality against the numeric value — the
        # exact type check happens in the decoder unit tests above.
        assert result.returned_values == 42

    def test_function_mode_captures_vector_return_value(self, fix_syspath):
        """A row vector returned from Octave round-trips as a NumPy
        1-D array — the same shape a Python reference returning
        ``np.arange(1, n+1)`` would produce."""
        (fix_syspath / "range_of.m").write_text(
            textwrap.dedent(
                """\
                function v = range_of(n)
                  v = 1:n;
                end
                """
            )
        )
        options = Options(
            language="octave",
            obj_name="range_of",
            sub_module="range_of",
            ref_module="range_of",
            args=(4,),
            weight=1,
        )
        result = OctaveRuntime().run(
            options,
            str(fix_syspath / "range_of.m"),
            StringIO(),
            iter([]),
        )
        assert isinstance(result.returned_values, np.ndarray)
        assert result.returned_values.tolist() == [1, 2, 3, 4]

    def test_function_mode_captures_multiple_return_values(self, fix_syspath):
        """``[a, b] = f(x)`` in Octave becomes ``(a, b)`` in Python,
        matching Python's own multiple-return convention."""
        (fix_syspath / "pair.m").write_text(
            textwrap.dedent(
                """\
                function [a, b] = pair(x)
                  a = x;
                  b = x + 1;
                end
                """
            )
        )
        options = Options(
            language="octave",
            obj_name="pair",
            sub_module="pair",
            ref_module="pair",
            args=(9,),
            weight=1,
        )
        result = OctaveRuntime().run(
            options,
            str(fix_syspath / "pair.m"),
            StringIO(),
            iter([]),
        )
        assert result.returned_values == (9, 10)

    def test_function_mode_void_function_gives_none(self, fix_syspath):
        """A function with no output arguments — ``nargout == 0`` —
        yields ``None`` (Python's convention for ‘no explicit
        return’).  The sidecar payload is an empty JSON array."""
        (fix_syspath / "printer.m").write_text(
            textwrap.dedent(
                """\
                function printer(x)
                  fprintf('got %d\\n', x);
                end
                """
            )
        )
        options = Options(
            language="octave",
            obj_name="printer",
            sub_module="printer",
            ref_module="printer",
            args=(5,),
            weight=1,
        )
        log = StringIO()
        result = OctaveRuntime().run(
            options,
            str(fix_syspath / "printer.m"),
            log,
            iter([]),
        )
        assert result.returned_values is None
        assert "got 5" in log.getvalue()

    @staticmethod
    def _returned(fix_syspath, expr):
        """Run ``y = <expr>`` as an Octave function and return its value."""
        (fix_syspath / "gen.m").write_text(f"function y = gen(n)\n  y = {expr};\nend\n")
        options = Options(
            language="octave",
            obj_name="gen",
            sub_module="gen",
            ref_module="gen",
            args=(1,),
            weight=1,
        )
        result = OctaveRuntime().run(
            options, str(fix_syspath / "gen.m"), StringIO(), iter([])
        )
        return result.returned_values

    @pytest.mark.parametrize(
        "expr, shape",
        [
            ("[1 2 3]", (3,)),
            ("[1;2;3]", (3, 1)),
            ("[1 2;3 4]", (2, 2)),
            ("zeros(1,0)", (0,)),
            ("zeros(0,1)", (0, 1)),
            ("zeros(0,3)", (0, 3)),
            ("zeros(3,0)", (3, 0)),
            ("reshape(1:8,2,2,2)", (2, 2, 2)),
        ],
    )
    def test_live_array_shapes_round_trip(self, fix_syspath, expr, shape):
        result = self._returned(fix_syspath, expr)
        assert result.shape == shape

    @pytest.mark.parametrize(
        "expr, dtype",
        [
            ("[2 4]", np.float64),
            ("[1.5 2]", np.float64),
            ("int32([1 2])", np.int32),
            ("uint8([1 2])", np.uint8),
            ("single([1.5 2])", np.float32),
            ("[true false]", np.bool_),
        ],
    )
    def test_live_array_dtypes(self, fix_syspath, expr, dtype):
        assert self._returned(fix_syspath, expr).dtype == dtype

    def test_live_scalar_types(self, fix_syspath):
        assert type(self._returned(fix_syspath, "5")) is float
        assert type(self._returned(fix_syspath, "int32(5)")) is int
        assert self._returned(fix_syspath, "true") is True
        assert type(self._returned(fix_syspath, "single(2.5)")) is float

    def test_live_nan_and_inf(self, fix_syspath):
        result = self._returned(fix_syspath, "[1 NaN -Inf]")
        assert result.dtype == np.float64
        assert math.isnan(result[1])
        assert result[2] == -math.inf
        assert math.isnan(self._returned(fix_syspath, "NaN"))

    def test_live_strings_and_char_matrix(self, fix_syspath):
        assert self._returned(fix_syspath, "'abc'") == "abc"
        assert self._returned(fix_syspath, "['ab';'cd']") == ["ab", "cd"]

    def test_live_cells(self, fix_syspath):
        assert self._returned(fix_syspath, "{1, 'a'}") == [1.0, "a"]
        assert self._returned(fix_syspath, "{1; 'a'}") == [[1.0], ["a"]]
        assert self._returned(fix_syspath, "{1, 2; 3, 4}") == [[1.0, 2.0], [3.0, 4.0]]
        assert self._returned(fix_syspath, "{}") == []

    def test_live_nested_cells_and_arrays_inside_cells(self, fix_syspath):
        result = self._returned(fix_syspath, "{[2 3], {2, 3}}")
        assert isinstance(result[0], np.ndarray)
        assert result[1] == [2.0, 3.0]
        assert self._returned(fix_syspath, "{{{'x'}}}") == [[["x"]]]
        col = self._returned(fix_syspath, "{int32([1;2]), single(2.5)}")
        assert col[0].dtype == np.int32
        assert col[0].shape == (2, 1)
        assert type(col[1]) is float
        assert self._returned(fix_syspath, "{{single(2.5)}}")[0][0] == 2.5
        assert self._returned(fix_syspath, "{{1; 2}, {}}") == [[[1.0], [2.0]], []]

    def test_live_struct(self, fix_syspath):
        assert self._returned(fix_syspath, "struct('a', 1, 'b', 'x')") == {
            "a": 1.0,
            "b": "x",
        }

    def test_live_void_and_multiple_still_work(self, fix_syspath):
        (fix_syspath / "pair2.m").write_text(
            "function [a, b] = pair2(x)\n  a = x;\n  b = [x; x];\nend\n"
        )
        options = Options(
            language="octave",
            obj_name="pair2",
            sub_module="pair2",
            ref_module="pair2",
            args=(3,),
            weight=1,
        )
        a, b = (
            OctaveRuntime()
            .run(options, str(fix_syspath / "pair2.m"), StringIO(), iter([]))
            .returned_values
        )
        assert a == 3.0
        assert b.shape == (2, 1)

    def test_octave_runtime_error_carries_stderr(self, fix_syspath):
        """Deliberately reference an undefined identifier so the
        subprocess exits nonzero, and check that the error text
        makes it back through :class:`OctaveRuntimeError`."""
        (fix_syspath / "bad.m").write_text("disp(undefined_variable)\n")
        options = Options(
            language="octave",
            obj_name="bad",
            sub_module="bad",
            ref_module="bad",
            weight=1,
        )
        with pytest.raises(OctaveRuntimeError) as excinfo:
            OctaveRuntime().run(
                options,
                str(fix_syspath / "bad.m"),
                StringIO(),
                iter([]),
            )
        assert "undefined_variable" in excinfo.value.stderr

    @pytest.mark.parametrize(
        ("text", "codes"),
        [
            ("a\nb", "97,10,98,"),
            ("a\r\nb", "97,13,10,98,"),
            ("it's\n", "105,116,39,115,10,"),
        ],
    )
    def test_string_arg_with_line_break_reaches_function(
        self, fix_syspath, text, codes
    ):
        (fix_syspath / "show_codes.m").write_text(
            "function show_codes(s)\n  fprintf('%d,', double(s));\nend\n"
        )
        options = Options(
            language="octave",
            obj_name="show_codes",
            sub_module="show_codes",
            ref_module="show_codes",
            args=(text,),
            weight=1,
        )
        log = StringIO()
        OctaveRuntime().run(options, str(fix_syspath / "show_codes.m"), log, iter([]))
        assert log.getvalue() == codes

    def test_empty_string_arg_reaches_function_as_char(self, fix_syspath):
        (fix_syspath / "show_class.m").write_text(
            "function show_class(s)\n  fprintf('%s', class(s));\nend\n"
        )
        options = Options(
            language="octave",
            obj_name="show_class",
            sub_module="show_class",
            ref_module="show_class",
            args=("",),
            weight=1,
        )
        log = StringIO()
        OctaveRuntime().run(options, str(fix_syspath / "show_class.m"), log, iter([]))
        assert log.getvalue() == "char"

    def test_input_entries_read_end_to_end(self, fix_syspath):
        """``input('Num: ')`` in script mode reads a value piped from
        ``entries`` and prints the result."""
        (fix_syspath / "main.m").write_text("x = input('Num: ');\ndisp(x*2)\n")
        options = Options(
            language="octave",
            obj_name="main",
            sub_module="main",
            ref_module="main",
            weight=1,
        )
        log = StringIO()
        OctaveRuntime().run(
            options,
            str(fix_syspath / "main.m"),
            log,
            iter([42]),
        )
        assert "84" in log.getvalue()

    def test_memory_limit_is_enforced(self, fix_syspath):
        """A script allocating more than ``memory_limit_GB`` fails
        under ``RLIMIT_AS`` and surfaces as ``OctaveRuntimeError``."""
        (fix_syspath / "big.m").write_text("x = zeros(11000, 11000);\n")
        options = Options(
            language="octave",
            obj_name="big",
            sub_module="big",
            ref_module="big",
            memory_limit_GB=0.25,
            weight=1,
        )
        with pytest.raises(OctaveRuntimeError):
            OctaveRuntime().run(
                options,
                str(fix_syspath / "big.m"),
                StringIO(),
                iter([]),
            )

    def test_output_overflow_raises_too_much_output(self, fix_syspath, monkeypatch):
        """Octave survives SIGXFSZ (it installs its own handler) and
        writes past the rlimit are truncated, so overflow is detected
        by capture-file size against ``FILE_SIZE_LIMIT``."""
        monkeypatch.setattr(octave_mod, "FILE_SIZE_LIMIT", 4096)
        (fix_syspath / "spam.m").write_text(
            "for i = 1:2000; fprintf('%d\\n', i); end\n"
        )
        options = Options(
            language="octave",
            obj_name="spam",
            sub_module="spam",
            ref_module="spam",
            weight=1,
        )
        with pytest.raises(OctaveRuntimeError, match="too much output"):
            OctaveRuntime().run(
                options,
                str(fix_syspath / "spam.m"),
                StringIO(),
                iter([]),
            )

    def test_process_group_reaped_after_normal_exit(self, fix_syspath):
        """A script that backgrounds ``sleep 30`` and returns normally
        leaves no member of its process group behind."""
        (fix_syspath / "bg.m").write_text("system('sleep 30 &');\n")
        options = Options(
            language="octave",
            obj_name="bg",
            sub_module="bg",
            ref_module="bg",
            weight=1,
        )

        pids = []
        real_popen = subprocess.Popen

        def recording_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            pids.append(proc.pid)
            return proc

        with patch(
            "generic_grader.runtimes.octave.subprocess.Popen",
            side_effect=recording_popen,
        ):
            OctaveRuntime().run(
                options,
                str(fix_syspath / "bg.m"),
                StringIO(),
                iter([]),
            )

        assert pids, "Popen was never called"
        deadline = time.monotonic() + 5
        while True:
            try:
                os.killpg(pids[0], 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, "process group survived"
            time.sleep(0.05)

    def test_function_mode_ref_and_sub_isolated_from_shared_dir(self, fix_syspath):
        """Live end-to-end check for the isolation the mocked test
        above documents: two ``.m`` files coexist in the same
        directory but define the *same* function name differently,
        and each ``run`` invocation resolves to the file it was
        pointed at — not to whichever one happens to share Octave's
        function-lookup priority.

        This is the exact scenario ``@reference_test`` produces, and
        it's what would silently break the ``function/*`` test types
        under Octave if the runtime didn't run each file from a
        private CWD.
        """
        (fix_syspath / "double_it.m").write_text(
            "function y = double_it(x)\n  y = x * 3;\nendfunction\n"
        )
        (fix_syspath / "ref_double_it.m").write_text(
            "function y = double_it(x)\n  y = x * 2;\nendfunction\n"
        )
        options = Options(
            language="octave",
            obj_name="double_it",
            sub_module="double_it",
            ref_module="ref_double_it",
            args=(21,),
            weight=1,
        )

        # Run the reference file explicitly; must return 42.
        ref_result = OctaveRuntime().run(
            options, str(fix_syspath / "ref_double_it.m"), StringIO(), iter([])
        )
        assert ref_result.returned_values == 42

        # Run the submission file explicitly; must return 63.
        sub_result = OctaveRuntime().run(
            options, str(fix_syspath / "double_it.m"), StringIO(), iter([])
        )
        assert sub_result.returned_values == 63


@pytest.mark.skipif(not _HAVE_OCTAVE, reason="GNU Octave not installed")
class TestFunctionModeStaging:
    """Function mode runs each file from a private copy so the
    reference and student never shadow each other, and can reach
    subfunctions that Octave hides from outside callers."""

    def _opts(self, obj_name, sub_module, ref_module="ref_none", **kw):
        return Options(
            language="octave",
            obj_name=obj_name,
            sub_module=sub_module,
            ref_module=ref_module,
            args=(3,),
            weight=1,
            **kw,
        )

    def _run(self, options, path):
        log = StringIO()
        OctaveRuntime().run(options, str(path), log, iter([]))
        return log.getvalue()

    def test_reference_file_does_not_run_student_code(self, fix_syspath):
        (fix_syspath / "foo.m").write_text(
            "function foo(x)\n  printf('student %d\\n', x);\nend\n"
        )
        (fix_syspath / "ref_foo.m").write_text(
            "function ref_foo(x)\n  printf('reference %d\\n', 2 * x);\nend\n"
        )
        options = self._opts("foo", "foo", "ref_foo")

        assert self._run(options, fix_syspath / "ref_foo.m") == "reference 6\n"
        assert self._run(options, fix_syspath / "foo.m") == "student 3\n"

    def test_subfunction_is_callable(self, fix_syspath):
        (fix_syspath / "sub.m").write_text(
            textwrap.dedent(
                """\
                function main_fn()
                  printf('main\\n');
                end
                function helper(x)
                  printf('helper %d\\n', 2 * x);
                end
                """
            )
        )
        options = self._opts("helper", "sub")
        assert self._run(options, fix_syspath / "sub.m") == "helper 6\n"

    def test_unterminated_subfunctions_get_a_hint(self, fix_syspath):
        (fix_syspath / "sub.m").write_text(
            "function main_fn()\n  printf('main\\n');\n"
            "function helper(x)\n  printf('helper\\n');\n"
        )
        options = self._opts("helper", "sub")
        with pytest.raises(OctaveRuntimeError) as excinfo:
            self._run(options, fix_syspath / "sub.m")
        assert "endfunction" in excinfo.value.stderr

    def test_sibling_helper_files_are_available(self, fix_syspath):
        (fix_syspath / "util_double.m").write_text(
            "function r = util_double(x)\n  r = 2 * x;\nend\n"
        )
        (fix_syspath / "foo.m").write_text(
            "function foo(x)\n  printf('%d\\n', util_double(x));\nend\n"
        )
        options = self._opts("foo", "foo")
        assert self._run(options, fix_syspath / "foo.m") == "6\n"

    def test_other_sides_file_is_not_copied(self, fix_syspath):
        (fix_syspath / "foo.m").write_text(
            "function foo(x)\n  printf('%d\\n', exist('ref_foo', 'file'));\nend\n"
        )
        (fix_syspath / "ref_foo.m").write_text("function ref_foo(x)\nend\n")
        options = self._opts("foo", "foo", "ref_foo")
        assert self._run(options, fix_syspath / "foo.m") == "0\n"

    def test_runs_in_a_private_directory_that_is_removed(self, fix_syspath):
        (fix_syspath / "foo.m").write_text(
            "function foo(x)\n  printf('%s\\n', pwd());\nend\n"
        )
        staged = []
        real_mkdtemp = octave_mod.tempfile.mkdtemp

        def recording_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            staged.append(path)
            return path

        with patch(
            "generic_grader.runtimes.octave.tempfile.mkdtemp",
            side_effect=recording_mkdtemp,
        ):
            out = self._run(self._opts("foo", "foo"), fix_syspath / "foo.m")

        assert len(staged) == 1
        assert out.strip() == os.path.realpath(staged[0])
        assert not os.path.exists(staged[0])

    def test_private_directory_removed_when_staging_fails(self, fix_syspath):
        (fix_syspath / "foo.m").write_text("function foo(x)\nend\n")
        staged = []
        real_mkdtemp = octave_mod.tempfile.mkdtemp

        def recording_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            staged.append(path)
            return path

        with (
            patch(
                "generic_grader.runtimes.octave.tempfile.mkdtemp",
                side_effect=recording_mkdtemp,
            ),
            patch(
                "generic_grader.runtimes.octave.shutil.copy2",
                side_effect=OSError("disk full"),
            ),
            pytest.raises(OSError, match="disk full"),
        ):
            self._run(self._opts("foo", "foo"), fix_syspath / "foo.m")

        assert staged
        assert not os.path.exists(staged[0])

    def test_private_directory_removed_when_octave_fails(self, fix_syspath):
        (fix_syspath / "foo.m").write_text("function foo(x)\n  error('nope');\nend\n")
        staged = []
        real_mkdtemp = octave_mod.tempfile.mkdtemp

        def recording_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            staged.append(path)
            return path

        with (
            patch(
                "generic_grader.runtimes.octave.tempfile.mkdtemp",
                side_effect=recording_mkdtemp,
            ),
            pytest.raises(OctaveRuntimeError),
        ):
            self._run(self._opts("foo", "foo"), fix_syspath / "foo.m")

        assert staged
        assert not os.path.exists(staged[0])


# ---------------------------------------------------------------------------
# LogLimitExceededError propagation
# ---------------------------------------------------------------------------
def test_log_limit_error_propagates_from_tee(fix_syspath):
    """When ``log_limit`` triggers inside ``_tee_to_log``, the same
    :class:`LogLimitExceededError` that fires for Python code fires
    for Octave — the caller in ``__User__`` already knows how to
    render it."""

    class LimitedLog:
        """Minimal shim exposing the ``write`` contract ``LogIO`` uses."""

        def write(self, data):
            raise LogLimitExceededError()

    with pytest.raises(LogLimitExceededError):
        OctaveRuntime._tee_to_log(b"anything at all", LimitedLog())


# ---------------------------------------------------------------------------
# Executable-override env var
# ---------------------------------------------------------------------------
def test_executable_env_var_is_read_at_module_import(monkeypatch):
    """``OCTAVE_EXECUTABLE`` is captured once at import time.  This
    test just documents the contract — changing it after import
    won't retro-actively change the runtime."""
    assert octave_mod.OCTAVE_EXECUTABLE  # non-empty default
    # Sanity: overriding the env post-import doesn't rebind the constant.
    monkeypatch.setenv("OCTAVE_EXECUTABLE", "made-up-name")
    assert octave_mod.OCTAVE_EXECUTABLE != "made-up-name"
