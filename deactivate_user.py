"""Make logins inactive (or active again) without deleting anything.

Usage:
    python deactivate_user.py deactivate a@x.com b@x.com --note "no longer a subscriber"
    python deactivate_user.py reactivate a@x.com
    python deactivate_user.py deactivate --domain citadel.com

A deactivated user cannot log in, any open session stops working, their API
token is refused, and they are left out of narrative emails. The account and
its whole activity history stay in the database.
"""
import argparse

from app import create_app, db
from app.models import User, UserDeactivation


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["deactivate", "reactivate"])
    parser.add_argument("emails", nargs="*")
    parser.add_argument("--domain", help="Apply to every user at this email domain, e.g. citadel.com")
    parser.add_argument("--note", help="Why (stored with the deactivation).")
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        users = []
        for e in args.emails:
            u = User.query.filter_by(email=e.strip().lower()).first()
            if u is None:
                raise SystemExit(f"No such user: {e}")
            users.append(u)
        if args.domain:
            users += User.query.filter(User.email.ilike("%@" + args.domain.strip().lower())).all()
        if not users:
            raise SystemExit("Nothing to do: give emails or --domain.")
        for u in users:
            row = UserDeactivation.query.filter_by(user_id=u.id).first()
            if args.action == "deactivate":
                if row:
                    print(f"already inactive: {u.email}")
                else:
                    db.session.add(UserDeactivation(user_id=u.id, note=args.note))
                    print(f"deactivated: {u.email}")
            else:
                if row:
                    db.session.delete(row)
                    print(f"reactivated: {u.email}")
                else:
                    print(f"already active: {u.email}")
        db.session.commit()


if __name__ == "__main__":
    main()
