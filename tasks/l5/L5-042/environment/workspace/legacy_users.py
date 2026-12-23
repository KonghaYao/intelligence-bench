class UserStore:
    def __init__(self):
        self._users = {}

    def add(self, user_id, email, name):
        self._users[user_id] = {"user_id": user_id, "email": email, "name": name}

    def get(self, user_id):
        item = self._users.get(user_id)
        return dict(item) if item is not None else None

    def list(self):
        return [dict(item) for item in self._users.values()]

    def delete(self, user_id):
        return self._users.pop(user_id, None) is not None
