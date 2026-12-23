import json

from . import coordinate


def main():
    case = {
        "change": {
            "id": "demo-change",
            "base_revision": "rev-1",
            "files": ["demo.py"],
        },
        "reviewers": [
            {"id": "reviewer-a", "roles": ["code"]},
        ],
        "tasks": [
            {
                "id": "task-1",
                "file": "demo.py",
                "required_role": "code",
                "priority": 1,
            }
        ],
    }

    def dispatch(task, reviewer_id):
        return {
            "status": "ok",
            "revision": "rev-1",
            "findings": [
                {
                    "rule": "demo-rule",
                    "line": 1,
                    "severity": "info",
                    "evidence": "demo evidence",
                }
            ],
        }

    report = coordinate(case, dispatch)
    json.dump(report, __import__("sys").stdout, ensure_ascii=False, indent=2)
    __import__("sys").stdout.write("\n")


if __name__ == "__main__":
    main()
