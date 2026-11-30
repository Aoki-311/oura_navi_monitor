from app.domain.user_identity import person_number_candidates


class TestNumberDirectory:
    """In-memory counterpart to the durable registry, for tests with synthetic snapshots."""
    __test__ = False

    def activity_chat_history(self, people, *, through):
        return {p["roster_id"]: (False, None) for p in people}

    def ensure_analytics_numbers(self, keys):
        if not hasattr(self, "_test_numbers"):
            self._test_numbers = {}
        for key in sorted(set(keys) - self._test_numbers.keys()):
            self._test_numbers[key] = next(number for number in person_number_candidates(key)
                                           if number not in self._test_numbers.values())
        return {key: self._test_numbers[key] for key in keys}


def expected_number(key):
    return next(person_number_candidates(key))
