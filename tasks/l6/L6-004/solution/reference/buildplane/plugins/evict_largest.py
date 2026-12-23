class LargestEviction:
    def order(self, objects):
        return sorted(list(objects), key=lambda obj: (-obj.size, obj.created_at, obj.hash))
