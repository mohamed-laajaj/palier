"""Stable logical row identities over chunked Arrow data."""

from collections.abc import Sequence

from .errors import PalierError


class RowIds(Sequence):
    """Keep large row keys in Arrow. Allocate a Python dict only for requested identities."""

    def __init__(self, column, name: str):
        import pyarrow as pa
        import pyarrow.compute as pc

        # Compare decoded values across chunks, not their dictionary indices.
        # Arrow kernels do not all support the view representation.
        if pa.types.is_dictionary(column.type):
            dtype = column.type.value_type
            if getattr(pa.types, "is_string_view", lambda _: False)(dtype):
                # Normalize the *dictionary* before decoding. Each chunk may
                # have a different index mapping, including null indices.
                column = pa.chunked_array([
                    pc.take(chunk.dictionary.cast(pa.large_string()), chunk.indices)
                    for chunk in column.chunks
                ], type=pa.large_string())
            else:
                column = column.cast(dtype)
        if getattr(pa.types, "is_string_view", lambda _: False)(column.type):
            column = column.cast(pa.large_string())
        self.column = column
        self.integer = pa.types.is_integer(column.type)
        if (not (self.integer or pa.types.is_string(column.type) or pa.types.is_large_string(column.type))
                or column.null_count or pc.count_distinct(column).as_py() != len(column)):
            raise PalierError(f"row_key {name!r} requires unique integer or string values.")

    def __len__(self):
        return len(self.column)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return tuple(self[j] for j in range(*i.indices(len(self))))
        return self.column[i].as_py()

    def lookup(self, values: tuple) -> dict:
        if not values:
            return {}
        import pyarrow as pa
        import pyarrow.compute as pc
        valid = []
        for v in values:
            if self.integer:
                if type(v) is not int:
                    continue
                width = self.column.type.bit_width
                signed = pa.types.is_signed_integer(self.column.type)
                if not (-(1 << (width - 1)) if signed else 0) <= v < (1 << (width - signed)):
                    continue
            elif type(v) is not str:
                continue
            valid.append(v)
        if not valid:
            return {}
        if len(valid) == 1:
            i = pc.index(self.column, valid[0]).as_py()
            return {valid[0]: i} if i >= 0 else {}
        indices = pc.index_in(pa.array(valid, type=self.column.type), value_set=self.column)
        return {key: i for key, i in zip(valid, indices.to_pylist()) if i is not None}
