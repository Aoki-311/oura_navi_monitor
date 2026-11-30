from app.domain.chat_usage import ChatUsage
from app.domain.user_identity import person_number_candidates


class TestNumberDirectory:
    """In-memory counterpart to the durable registry, for tests with synthetic snapshots."""
    __test__ = False

    def trace_user(self, key, view):
        from app.repositories.trace_roster import trace_lookup
        return trace_lookup(self.list_users(include_inactive=True), self).get((view, key))

    def activity_chat_history(self, people, *, through, window, published):
        return {p["roster_id"]: ChatUsage(used=False, complete=True) for p in people}

    def confirmed_activity_replays(self, people, *, chat_through, news_through):
        completed = getattr(self, "completed_activity_replays", set())
        return completed.intersection(person["roster_id"] for person in people)

    def ensure_analytics_numbers(self, keys):
        if not hasattr(self, "_test_numbers"):
            self._test_numbers = {}
        for key in sorted(set(keys) - self._test_numbers.keys()):
            self._test_numbers[key] = next(number for number in person_number_candidates(key)
                                           if number not in self._test_numbers.values())
        return {key: self._test_numbers[key] for key in keys}


def expected_number(key):
    return next(person_number_candidates(key))
