import pyarrow as pa
import pytest
from palier.errors import PalierError
from palier.row_ids import RowIds


def test_large_sparse_row_ids_do_not_request_python_table():
    keys = RowIds(pa.chunked_array([range(3000), range(3000, 10000)], type=pa.int16()), "id")
    assert keys.lookup((197, 2000, True, 40000, "2", 8700)) == {197:197, 2000:2000, 8700:8700}
    assert keys.lookup((7000,)) == {7000:7000}
    assert keys[2500] == 2500
    with pytest.raises(PalierError, match="unique"):
        RowIds(pa.chunked_array([[1, 2], [2, 9]]), "id")
    with pytest.raises(PalierError, match="unique"):
        RowIds(pa.chunked_array([[None, 1]]), "id")


@pytest.mark.parametrize("size", [4095, 4096])
@pytest.mark.parametrize("representation", ["dictionary", "string_view", "dictionary_string_view"])
def test_row_key_arrow_storage_does_not_change_logical_identity(size, representation):
    values = [str(n) for n in range(size)]
    if "string_view" in representation:
        if not hasattr(pa, "string_view"):
            pytest.skip("string views unavailable")
        column = pa.array(values, type=pa.string_view())
        if representation == "dictionary_string_view":
            column = pa.chunked_array([
                pa.DictionaryArray.from_arrays(pa.array(range(len(part))), part)
                for part in (column[:2], column[2:])
            ])
    else:
        column = pa.chunked_array([pa.array(part).dictionary_encode() for part in (values[:2], values[2:])])
    ids = RowIds(pa.table({"id": column})["id"], "id")
    assert ids[-1] == str(size - 1) and len(ids) == size
    assert ids.lookup(("1", "3", "3", "unknown", True)) == {"1": 1, "3": 3}
