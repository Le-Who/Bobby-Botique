"""Restricted edit distance shared by the game-specific matching policies."""


def restricted_edit_distance(left: str, right: str, *, limit: int | None = None) -> int:
    """Return the restricted edit distance, or limit + 1 for a distance beyond the cutoff."""
    rows, columns = len(left), len(right)
    radius = max(rows, columns) if limit is None else limit
    over = radius + 1
    if abs(rows - columns) > radius:
        return over
    if columns == 0:
        return rows
    if rows == 0:
        return columns

    previous_previous = [0] * (columns + 1)
    previous = list(range(columns + 1))
    current = [0] * (columns + 1)

    for row in range(1, rows + 1):
        start = max(1, row - radius)
        end = min(columns, row + radius)
        current[start - 1] = row if start == 1 else over
        if end < columns:
            current[end + 1] = over
        left_char = left[row - 1]
        left_previous_char = left[row - 2] if row > 1 else None
        for column in range(start, end + 1):
            right_char = right[column - 1]
            cost = 0 if left_char == right_char else 1
            current[column] = min(
                previous[column] + 1,
                current[column - 1] + 1,
                previous[column - 1] + cost,
            )
            if row > 1 and column > 1 and left_char == right[column - 2] and left_previous_char == right_char:
                current[column] = min(
                    current[column],
                    previous_previous[column - 2] + cost,
                )

        if limit is not None and min(current[start - 1 : end + 1]) > radius:
            return over
        previous_previous, previous, current = previous, current, previous_previous

    return min(previous[columns], over)
