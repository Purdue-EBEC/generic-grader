import numpy as np
import pytest

from generic_grader.utils.array_diff import array_compare, array_diff_details
from generic_grader.utils.mocks import make_mock_function_raise_error

# Test cases for array_diff_details function.


def test_array_diff_details_argwhere_exception(monkeypatch):
    a = np.array([1, 2, 3])
    b = np.array([1, 9, 3])

    # Force argwhere to raise so diff_indices becomes None
    monkeypatch.setattr(np, *make_mock_function_raise_error("argwhere", RuntimeError))

    text = array_diff_details(a, b)
    assert "no differing indices found" in text


def test_array_diff_details_out_of_bounds(monkeypatch):
    a = np.array([1, 2, 3])
    b = np.array([1, 9, 3])

    # Make argwhere return an out-of-bounds index
    monkeypatch.setattr(np, "argwhere", lambda x: np.array([[100]]))

    text = array_diff_details(a, b)
    assert "<out-of-bounds>" in text


def test_array_diff_details_empty_arrays():
    a = np.array([], dtype=float)
    b = np.array([], dtype=float)
    text = array_diff_details(a, b)
    assert "no differing indices found" in text


def test_array_diff_details_float_arrays():
    a = np.array([1.0, 2.0, 3.0])
    b = np.array([1.0, 2.0, 3.1])
    text = array_diff_details(a, b)
    # Check that a differing index is reported and shows expected/actual values
    assert "at (2,)" in text
    assert "expected=" in text and "actual=" in text and "3.0" in text and "3.1" in text


def test_array_diff_details_int_arrays():
    a = np.array([1, 2, 3])
    b = np.array([1, 9, 3])
    text = array_diff_details(a, b)
    assert "at (1,)" in text


def test_array_diff_details_propagates(monkeypatch):
    a = np.array([1.0, 2.0, 3.0])
    b = np.array([1.0, 2.0, 3.1])

    # Force array_diff_details to raise
    monkeypatch.setattr(np, *make_mock_function_raise_error("isclose", RuntimeError))

    with pytest.raises(RuntimeError, match="Your program unexpectedly called `isclose"):
        array_diff_details(a, b)


def test_array_diff_details_uses_tolerances():
    """Differences below np.isclose defaults but above the given tolerance are reported."""
    a = np.array([0.5, 0.25, 0.125], dtype=np.float32)
    b = (a + np.float32(5.96e-08)).astype(np.float32)

    # Loose np.isclose defaults (rtol=1e-5, atol=1e-8) consider these equal.
    assert "no differing indices found" in array_diff_details(
        a, b, rtol=1e-5, atol=1e-8
    )

    # With the tighter tolerances used by array_compare, the difference is reported.
    text = array_diff_details(a, b, rtol=1e-07, atol=0.0)
    assert "no differing indices found" not in text
    assert "at (0,)" in text


def test_array_diff_details_respects_atol():
    """A difference within atol is not reported when atol is supplied."""
    a = np.array([0.0, 0.0, 0.0])
    b = np.array([0.0, 1e-9, 0.0])

    text = array_diff_details(a, b, rtol=0.0, atol=1e-8)
    assert "no differing indices found" in text


# Test cases for array_compare function.


def test_array_compare_diff_dtype():
    a = np.array([1, 2, 3], dtype=int)
    b = np.array([1, 2, 3], dtype=float)
    equal, details = array_compare(a, b)
    assert not equal
    assert "dtype" in details


def test_array_compare_dtype_access_raises():
    """Test that array_compare handles objects whose dtype attribute raises."""

    class BadDtype:
        @property
        def dtype(self):
            raise RuntimeError("dtype access failed")

        @property
        def shape(self):
            return (3,)

    bad_obj = BadDtype()
    normal_array = np.array([1, 2, 3])

    # When actual has a bad dtype, array_compare should set dtype to None
    # and continue, eventually returning False with details
    equal, details = array_compare(bad_obj, normal_array)
    assert not equal
    assert "dtype=None" in details


def test_array_compare_diff_shape():
    a = np.array([1, 2, 3])
    b = np.array([[1, 2, 5, 3]])
    equal, details = array_compare(a, b)
    assert not equal
    assert "shape" in details


def test_array_compare_shape_access_raises():
    """Test that array_compare handles objects whose shape attribute raises."""

    class BadShape:
        @property
        def dtype(self):
            return float

        @property
        def shape(self):
            raise RuntimeError("shape access failed")

    bad_obj = BadShape()
    normal_array = np.array([1.0, 2.0, 3.0])

    # When actual has a bad shape, array_compare should set shape to None
    # and continue, eventually returning False with details
    equal, details = array_compare(bad_obj, normal_array)
    assert not equal
    assert "shape=None" in details


def test_array_compare_equal_floating():
    a = np.array([1.0, 2.0, 3.0])
    b = np.array([1.0, 2.0, 3.0])
    equal, _ = array_compare(a, b)
    assert equal


def test_array_compare_equal_integer():
    a = np.array([1, 2, 3])
    b = np.array([1, 2, 3])
    equal, _ = array_compare(a, b)
    assert equal


def test_array_compare_not_equal():
    a = np.array([1, 2, 3])
    b = np.array([1, 9, 3])
    equal, details = array_compare(a, b)
    assert not equal
    assert "at (1,)" in details
    assert "actual=" in details and "9" in details
    assert "expected=" in details and "2" in details


def test_array_compare_propagates_allclose(monkeypatch):
    a = np.array([1.0, 2.0, 3.0])
    b = np.array([1.0, 2.0, 3.0001])

    # Force allclose to raise
    monkeypatch.setattr(np, *make_mock_function_raise_error("allclose", RuntimeError))

    try:
        array_compare(a, b)
    except RuntimeError:
        # expected
        return
    raise AssertionError("array_compare did not propagate RuntimeError")


def test_array_compare_propagates_array_equal(monkeypatch):
    """Propagates exceptions from np.array_equal on the exact path
    (integer arrays at rtol == atol == 0)."""
    a = np.array([1, 2, 3])
    b = np.array([1, 2, 3])

    # Force array_equal to raise
    monkeypatch.setattr(
        np, *make_mock_function_raise_error("array_equal", RuntimeError)
    )

    with pytest.raises(RuntimeError, match="Your program unexpectedly called"):
        array_compare(a, b, rtol=0.0, atol=0.0)


def test_array_compare_tolerance_within_rtol():
    """Test that arrays within relative tolerance are considered equal."""
    a = np.array([1.0, 2.0, 3.0])
    b = np.array([1.0, 2.00001, 3.0])
    equal, _ = array_compare(a, b, rtol=1e-4, atol=0.0)
    assert equal


def test_array_compare_tolerance_outside_rtol():
    """Test that arrays outside relative tolerance are not equal."""
    a = np.array([1.0, 2.0, 3.0])
    b = np.array([1.0, 2.001, 3.0])
    equal, details = array_compare(a, b, rtol=1e-5, atol=0.0)
    assert not equal
    assert "at (1,)" in details


def test_array_compare_tolerance_within_atol():
    """Test that arrays within absolute tolerance are considered equal."""
    a = np.array([0.0, 0.0, 0.0])
    b = np.array([0.0, 1e-9, 0.0])
    equal, _ = array_compare(a, b, rtol=0.0, atol=1e-8)
    assert equal


def test_array_compare_tolerance_outside_atol():
    """Test that arrays outside absolute tolerance are not equal."""
    a = np.array([0.0, 0.0, 0.0])
    b = np.array([0.0, 1e-6, 0.0])
    equal, details = array_compare(a, b, rtol=0.0, atol=1e-8)
    assert not equal
    assert "at (1,)" in details


def test_array_compare_uint8_within_atol():
    """Issue #217: integer arrays honor absolute_tolerance (atol=1.0 is
    the real gaussian_filter config)."""
    a = np.full((4, 4), 254, dtype=np.uint8)
    b = np.full((4, 4), 255, dtype=np.uint8)
    equal, _ = array_compare(a, b, rtol=1e-7, atol=1.0)
    assert equal


def test_array_compare_uint8_outside_atol():
    a = np.full((4, 4), 253, dtype=np.uint8)
    b = np.full((4, 4), 255, dtype=np.uint8)
    equal, details = array_compare(a, b, rtol=1e-7, atol=1.0)
    assert not equal
    assert "at (0, 0)" in details


def test_array_compare_uint8_issue_repro_atol_2():
    # The issue's quoted repro: atol=2.0, diff 1 passes, diff 3 fails.
    b = np.full((4, 4), 255, dtype=np.uint8)
    assert array_compare(np.full((4, 4), 254, np.uint8), b, atol=2.0)[0]
    assert not array_compare(np.full((4, 4), 252, np.uint8), b, atol=2.0)[0]


def test_array_compare_int_default_band_reaches_one_at_1e7():
    a = np.array([10_000_001], dtype=np.int64)
    b = np.array([10_000_000], dtype=np.int64)
    assert array_compare(a, b)[0]
    assert not array_compare(a + 1, b)[0]


def test_array_compare_exact_settings_avoid_float64_promotion():
    # rtol=atol=0 must use np.array_equal: allclose promotes to float64
    # and would call 2**62 + 1 equal to 2**62.
    a = np.array([2**62 + 1], dtype=np.int64)
    b = np.array([2**62], dtype=np.int64)
    equal, details = array_compare(a, b, rtol=0.0, atol=0.0)
    assert not equal
    assert "at (0,)" in details


def test_array_compare_large_int64_small_atol_is_exact():
    # Float64 promotion would call these equal at atol=0.5; the integer
    # path must agree with the scalar rule in deep_compare.
    a = np.array([2**62 + 1], dtype=np.int64)
    b = np.array([2**62], dtype=np.int64)
    assert not array_compare(a, b, rtol=0.0, atol=0.5)[0]
    assert array_compare(a, b, rtol=0.0, atol=1.0)[0]


def test_array_compare_int64_extremes_do_not_wrap():
    lo = np.array([np.iinfo(np.int64).min], dtype=np.int64)
    hi = np.array([np.iinfo(np.int64).max], dtype=np.int64)
    assert not array_compare(lo, hi, rtol=0.0, atol=1.0)[0]
    assert array_compare(lo, hi, rtol=0.0, atol=2.0**64)[0]
    big = np.array([np.iinfo(np.uint64).max], dtype=np.uint64)
    zero = np.array([0], dtype=np.uint64)
    assert not array_compare(big, zero, rtol=0.0, atol=1.0)[0]


def test_array_compare_int_failure_reports_tolerance():
    a = np.array([10], dtype=np.uint8)
    b = np.array([20], dtype=np.uint8)
    equal, details = array_compare(a, b, rtol=0.0, atol=1.0)
    assert not equal
    assert "rtol=0.0" in details and "atol=1.0" in details


def test_array_compare_failure_reports_tolerance_once():
    a = np.array([1.0, 2.0])
    b = np.array([1.0, 5.0])
    _, details = array_compare(a, b, rtol=0.0, atol=1.0)
    assert details.count("atol=1.0") == 1
    assert details.endswith("(tolerance: rtol=0.0, atol=1.0)")
    # No differing indices: the existing message already carries them.
    details = array_diff_details(a, a, rtol=0.0, atol=1.0)
    assert details.count("atol=1.0") == 1


def test_array_compare_non_numeric_dtypes_stay_exact():
    a = np.array([True, False])
    b = np.array([True, True])
    assert not array_compare(a, b, atol=2.0)[0]
    da = np.array(["2020-01-01", "2020-01-02"], dtype="datetime64[D]")
    db = np.array(["2020-01-01", "2020-01-03"], dtype="datetime64[D]")
    assert not array_compare(da, db, atol=2.0)[0]


def test_array_compare_timedelta_arrays_stay_exact():
    # np.timedelta64 subclasses signedinteger, so the old issubdtype
    # guard sent it to np.allclose, which raises UFuncTypeError
    # (float64 + m8[s]).  dtype kind "m" must compare exactly.
    a = np.array([1, 2], dtype="m8[s]")
    b = np.array([1, 2], dtype="m8[s]")
    c = np.array([1, 3], dtype="m8[s]")
    assert array_compare(a, b)[0]  # default tolerances
    assert not array_compare(a, c)[0]
    assert array_compare(a, b, atol=2.0)[0]
    assert not array_compare(a, c, atol=2.0)[0]


def test_array_compare_structured_and_object_dtypes_stay_exact_at_atol():
    # Only real numeric kinds (f/i/u) ever apply tolerance: a 0.5
    # difference inside atol=2.0 must still fail for structured and
    # object dtypes.
    sa = np.array([(1.0,), (2.0,)], dtype=[("a", "f8")])
    sb = np.array([(1.0,), (2.5,)], dtype=[("a", "f8")])
    sc = np.array([(1.0,), (2.0,)], dtype=[("a", "f8")])
    assert array_compare(sa, sc, atol=2.0)[0]
    assert not array_compare(sa, sb, atol=2.0)[0]
    oa = np.array([1, 2], dtype=object)
    ob = np.array([1, 3], dtype=object)
    oc = np.array([1, 2], dtype=object)
    assert array_compare(oa, oc, atol=2.0)[0]
    assert not array_compare(oa, ob, atol=2.0)[0]


def test_array_compare_equal_integer_arrays_skip_allclose(monkeypatch):
    # Exact equality implies within tolerance, so equal integer arrays
    # must return before np.allclose allocates its float64 temporaries.
    a = np.full((4, 4), 254, dtype=np.uint8)
    b = np.full((4, 4), 254, dtype=np.uint8)
    monkeypatch.setattr(np, *make_mock_function_raise_error("allclose", RuntimeError))
    equal, _ = array_compare(a, b, rtol=1e-7, atol=1.0)
    assert equal


def test_array_compare_int_nan_tolerance_admits_only_exact_equality():
    a = np.array([1, 2], dtype=np.uint64)
    b = np.array([1, 3], dtype=np.uint64)
    assert array_compare(a, a, rtol=0.0, atol=float("nan"))[0]
    assert not array_compare(a, b, rtol=0.0, atol=float("nan"))[0]
    assert not array_compare(a, b, rtol=float("nan"), atol=0.0)[0]


def test_array_diff_details_uint8_consistent_with_compare():
    # Issue #207: a failing comparison must report differing indices.
    a = np.full((2, 2), 253, dtype=np.uint8)
    b = np.full((2, 2), 255, dtype=np.uint8)
    equal, details = array_compare(a, b, atol=1.0)
    assert not equal
    assert "at (0, 0)" in details


def test_array_compare_failure_reports_differing_indices():
    """A failing comparison must not report 'no differing indices found'.

    Regression test for issue #207: array_compare decides equality with the
    caller's tolerances, but array_diff_details used np.isclose defaults, so a
    failure could be reported with the self-contradictory message
    'Details: no differing indices found'.
    """
    a = np.array([0.5, 0.25, 0.125], dtype=np.float32)
    b = (a + np.float32(5.96e-08)).astype(np.float32)

    equal, details = array_compare(a, b)
    assert not equal
    assert "no differing indices found" not in details
    assert "at (0,)" in details


def test_array_compare_passes_tolerances_to_details():
    """array_compare forwards its rtol/atol to array_diff_details."""
    a = np.array([0.0, 0.0, 0.0])
    b = np.array([0.0, 1e-6, 0.0])

    # Outside atol -> failure, and the differing index is reported.
    equal, details = array_compare(a, b, rtol=0.0, atol=1e-8)
    assert not equal
    assert "at (1,)" in details

    # Within atol -> equal, so no details are produced.
    equal, details = array_compare(a, b, rtol=0.0, atol=1e-5)
    assert equal
    assert details == ""


def test_array_compare_2d_arrays():
    """Test comparison of 2D arrays."""
    a = np.array([[1, 2], [3, 4]])
    b = np.array([[1, 2], [3, 9]])
    equal, details = array_compare(a, b)
    assert not equal
    assert "at (1, 1)" in details
    assert "4" in details and "9" in details


def test_array_compare_3d_arrays():
    """Test comparison of 3D arrays."""
    a = np.ones((2, 3, 4))
    b = np.ones((2, 3, 4))
    b[1, 2, 3] = 999
    equal, details = array_compare(a, b)
    assert not equal
    assert "at (1, 2, 3)" in details


def test_array_compare_nan_handling():
    """Test that NaN values are properly detected as differences."""
    a = np.array([1.0, 2.0, 3.0])
    b = np.array([1.0, np.nan, 3.0])
    equal, details = array_compare(a, b)
    assert not equal
    assert "at (1,)" in details


def test_array_compare_both_nan():
    """NaN in the same position of both arrays is equal, as for scalars."""
    a = np.array([1.0, np.nan, 3.0])
    b = np.array([1.0, np.nan, 3.0])
    equal, _ = array_compare(a, b)
    assert equal


def test_array_compare_inf_handling():
    """Test comparison with infinity values."""
    a = np.array([1.0, np.inf, 3.0])
    b = np.array([1.0, np.inf, 3.0])
    equal, _ = array_compare(a, b)
    assert equal


def test_array_compare_inf_mismatch():
    """Test that different infinities are detected."""
    a = np.array([1.0, np.inf, 3.0])
    b = np.array([1.0, -np.inf, 3.0])
    equal, details = array_compare(a, b)
    assert not equal
    assert "at (1,)" in details


def test_array_diff_details_max_samples():
    """Test that max_samples limits the number of differences reported."""
    a = np.array([0, 0, 0, 0, 0, 0, 0, 0])
    b = np.array([1, 2, 3, 4, 5, 6, 7, 8])

    text = array_diff_details(a, b, max_samples=3)
    # Should only report first 3 differences
    assert "at (0,)" in text
    assert "at (1,)" in text
    assert "at (2,)" in text
    # Should not report beyond max_samples
    assert "at (4,)" not in text


def test_array_diff_details_single_element():
    """Test diff details for single-element arrays."""
    a = np.array([5])
    b = np.array([10])
    text = array_diff_details(a, b)
    assert "at (0,)" in text
    assert "5" in text and "10" in text


def test_array_compare_single_element():
    """Test comparison of single-element arrays."""
    a = np.array([42])
    b = np.array([42])
    equal, _ = array_compare(a, b)
    assert equal


def test_array_compare_complex_dtype():
    """Test comparison of complex number arrays."""
    a = np.array([1 + 2j, 3 + 4j])
    b = np.array([1 + 2j, 3 + 4j])
    equal, _ = array_compare(a, b)
    assert equal


def test_array_compare_complex_dtype_mismatch():
    """Test detection of differences in complex arrays."""
    a = np.array([1 + 2j, 3 + 4j])
    b = np.array([1 + 2j, 3 + 5j])
    equal, details = array_compare(a, b)
    assert not equal
    assert "at (1,)" in details


def test_array_compare_structured_array():
    """Test comparison of structured arrays."""
    dt = np.dtype([("x", "i4"), ("y", "f8")])
    a = np.array([(1, 2.0), (3, 4.0)], dtype=dt)
    b = np.array([(1, 2.0), (3, 4.0)], dtype=dt)
    equal, _ = array_compare(a, b)
    assert equal


def test_array_compare_structured_array_mismatch():
    """Test detection of differences in structured arrays."""
    dt = np.dtype([("x", "i4"), ("y", "f8")])
    a = np.array([(1, 2.0), (3, 4.0)], dtype=dt)
    b = np.array([(1, 2.0), (3, 9.0)], dtype=dt)
    equal, details = array_compare(a, b)
    assert not equal
    assert "at (1,)" in details


def test_array_compare_bool_arrays():
    """Test comparison of boolean arrays."""
    a = np.array([True, False, True])
    b = np.array([True, False, True])
    equal, _ = array_compare(a, b)
    assert equal


def test_array_compare_bool_arrays_mismatch():
    """Test detection of differences in boolean arrays."""
    a = np.array([True, False, True])
    b = np.array([True, True, True])
    equal, details = array_compare(a, b)
    assert not equal
    assert "at (1,)" in details


def test_array_diff_details_2d_multiple_diffs():
    """Test that diff details correctly reports multiple differences in 2D arrays."""
    a = np.array([[1, 2, 3], [4, 5, 6], [7, 8, 9]])
    b = np.array([[1, 99, 3], [4, 5, 88], [7, 77, 9]])

    text = array_diff_details(a, b, max_samples=10)
    # Should report all three differences
    assert "at (0, 1)" in text and "99" in text
    assert "at (1, 2)" in text and "88" in text
    assert "at (2, 1)" in text and "77" in text


def test_array_compare_nan_in_same_position_is_equal():
    a = np.array([1.0, np.nan, 3.0])
    assert array_compare(a, a.copy())[0]


def test_array_compare_one_sided_nan_is_flagged():
    a = np.array([1.0, np.nan, 3.0])
    b = np.array([1.0, 2.0, 3.0])
    equal, details = array_compare(a, b)
    assert not equal
    assert "at (1,)" in details


def test_array_compare_details_skip_matching_nan():
    """Only the real mismatch is reported, not the matching NaN."""
    a = np.array([np.nan, 5.0])
    b = np.array([np.nan, 6.0])
    _, details = array_compare(a, b)
    assert "at (1,)" in details
    assert "at (0,)" not in details
