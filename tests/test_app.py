import pytest
from app import create_app, db, LeaveRequest, User


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("SMTP_EMAIL", raising=False)
    monkeypatch.delenv("SMTP_APP_PASSWORD", raising=False)

    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "WTF_CSRF_ENABLED": False,
        "RATELIMIT_ENABLED": False
    })

    with app.test_client() as client:
        with app.app_context():
            db.create_all()
        yield client


def register(client, name, email, password, role, practice=None, manager_id=None):
    with client.application.app_context():
        from app import Organization, OrgRole, OrgPractice, Invite, db
        import secrets as secrets_module
        from datetime import datetime, timedelta

        org = Organization.query.first()
        if org is None:
            org = Organization(name="Test Org")
            db.session.add(org)
            db.session.commit()

        org_role = OrgRole.query.filter_by(organization_id=org.id, title=role).first()
        if org_role is None:
            level_map = {
                "Employee": 1,
                "Manager": 2,
                "Senior Manager": 3,
                "Head of Practice": 4
            }
            org_role = OrgRole(organization_id=org.id, title=role, level=level_map.get(role, 1))
            db.session.add(org_role)
            db.session.commit()

        org_practice_id = None
        if practice:
            org_practice = OrgPractice.query.filter_by(organization_id=org.id, name=practice).first()
            if org_practice is None:
                org_practice = OrgPractice(organization_id=org.id, name=practice)
                db.session.add(org_practice)
                db.session.commit()
            org_practice_id = org_practice.id

        token = secrets_module.token_urlsafe(16)
        invite = Invite(
            token=token,
            organization_id=org.id,
            expires_at=datetime.utcnow() + timedelta(days=7),
            name=name,
            email=email,
            org_role_id=org_role.id,
            org_practice_id=org_practice_id,
            manager_id=manager_id
        )
        db.session.add(invite)
        db.session.commit()

    return client.post("/register", data={
        "invite": token,
        "password": password,
        "confirm_password": password
    })


def login(client, email, password):
    return client.post("/login", data={
        "email": email,
        "password": password
    })


def test_submit_leave_request_does_not_deduct_balance_immediately(client):
    register(client, "Test Employee", "employee@test.com", "pass12345", "Employee")
    login(client, "employee@test.com", "pass12345")

    client.post("/apply", data={
        "leave_type": "Sick",
        "start_date": "2026-08-03",
        "end_date": "2026-08-05",
        "reason": "Testing"
    })

    with client.application.app_context():
        user = User.query.filter_by(email="employee@test.com").first()
        assert user.leave_balance == 24

        saved_request = LeaveRequest.query.filter_by(user_id=user.id).first()
        assert saved_request is not None
        assert saved_request.status == "Pending"


def test_weekend_days_excluded_from_business_day_count(client):
    register(client, "Weekend Tester", "weekend@test.com", "pass12345", "Employee")
    login(client, "weekend@test.com", "pass12345")

    response = client.post("/apply", data={
        "leave_type": "Casual",
        "start_date": "2026-08-07",
        "end_date": "2026-08-10",
        "reason": "Long weekend"
    }, follow_redirects=True)

    assert b">2<" in response.data


def test_employee_cannot_access_manage_page(client):
    register(client, "Regular Employee", "regular@test.com", "pass12345", "Employee")
    login(client, "regular@test.com", "pass12345")

    response = client.get("/manage")
    assert response.status_code == 403


def test_employee_only_sees_own_requests(client):
    register(client, "Employee A", "empA@test.com", "pass12345", "Employee")
    register(client, "Employee B", "empB@test.com", "pass12345", "Employee")

    login(client, "empA@test.com", "pass12345")
    client.post("/apply", data={
        "leave_type": "Sick", "start_date": "2026-08-03",
        "end_date": "2026-08-03", "reason": "A's request"
    })
    client.get("/logout")

    login(client, "empB@test.com", "pass12345")
    response = client.get("/requests")
    assert b"A's request" not in response.data


def test_full_hierarchy_chain_development_practice(client):
    register(client, "Head H", "headh@test.com", "pass12345", "Head of Practice", "Development")
    with client.application.app_context():
        head_h_id = User.query.filter_by(email="headh@test.com").first().id

    register(client, "Senior S", "seniors@test.com", "pass12345", "Senior Manager", "Development", head_h_id)
    with client.application.app_context():
        senior_s_id = User.query.filter_by(email="seniors@test.com").first().id

    register(client, "Manager M", "managerm@test.com", "pass12345", "Manager", "Development", senior_s_id)
    with client.application.app_context():
        manager_m_id = User.query.filter_by(email="managerm@test.com").first().id

    register(client, "Employee E", "employeee@test.com", "pass12345", "Employee", "Development", manager_m_id)

    login(client, "employeee@test.com", "pass12345")
    client.post("/apply", data={
        "leave_type": "Casual", "start_date": "2026-08-03",
        "end_date": "2026-08-03", "reason": "E leave"
    })
    client.get("/logout")

    login(client, "managerm@test.com", "pass12345")
    response = client.get("/manage")
    assert b"E leave" in response.data
    with client.application.app_context():
        pending = LeaveRequest.query.filter_by(reason="E leave").first()
        req_id = pending.id
    client.post(f"/manage/{req_id}/approve", data={"comment": "Approved by M"})
    client.get("/logout")

    login(client, "managerm@test.com", "pass12345")
    client.post("/apply", data={
        "leave_type": "Sick", "start_date": "2026-08-04",
        "end_date": "2026-08-04", "reason": "M leave"
    })
    client.get("/logout")

    login(client, "seniors@test.com", "pass12345")
    response = client.get("/manage")
    assert b"M leave" in response.data
    with client.application.app_context():
        pending = LeaveRequest.query.filter_by(reason="M leave").first()
        req_id = pending.id
    client.post(f"/manage/{req_id}/approve", data={"comment": "Approved by S"})
    client.get("/logout")

    login(client, "seniors@test.com", "pass12345")
    client.post("/apply", data={
        "leave_type": "Annual", "start_date": "2026-08-05",
        "end_date": "2026-08-05", "reason": "S leave"
    })
    client.get("/logout")

    login(client, "headh@test.com", "pass12345")
    response = client.get("/manage")
    assert b"S leave" in response.data
    with client.application.app_context():
        pending = LeaveRequest.query.filter_by(reason="S leave").first()
        req_id = pending.id
    client.post(f"/manage/{req_id}/approve", data={"comment": "Approved by H"})

    with client.application.app_context():
        assert LeaveRequest.query.filter_by(reason="E leave").first().status == "Approved"
        assert LeaveRequest.query.filter_by(reason="M leave").first().status == "Approved"
        assert LeaveRequest.query.filter_by(reason="S leave").first().status == "Approved"


def test_separate_practice_hierarchies_are_isolated(client):
    register(client, "Head Dev", "headdev@test.com", "pass12345", "Head of Practice", "Development")
    with client.application.app_context():
        head_dev_id = User.query.filter_by(email="headdev@test.com").first().id

    register(client, "Manager Dev", "managerdev@test.com", "pass12345", "Manager", "Development", head_dev_id)
    with client.application.app_context():
        manager_dev_id = User.query.filter_by(email="managerdev@test.com").first().id

    register(client, "Employee Dev", "employeedev@test.com", "pass12345", "Employee", "Development", manager_dev_id)

    register(client, "Head Fin", "headfin@test.com", "pass12345", "Head of Practice", "Finance")
    with client.application.app_context():
        head_fin_id = User.query.filter_by(email="headfin@test.com").first().id

    register(client, "Manager Fin", "managerfin@test.com", "pass12345", "Manager", "Finance", head_fin_id)
    with client.application.app_context():
        manager_fin_id = User.query.filter_by(email="managerfin@test.com").first().id

    register(client, "Employee Fin", "employeefin@test.com", "pass12345", "Employee", "Finance", manager_fin_id)

    login(client, "employeedev@test.com", "pass12345")
    client.post("/apply", data={
        "leave_type": "Casual", "start_date": "2026-08-10",
        "end_date": "2026-08-10", "reason": "Dev leave request"
    })
    client.get("/logout")

    login(client, "employeefin@test.com", "pass12345")
    client.post("/apply", data={
        "leave_type": "Casual", "start_date": "2026-08-11",
        "end_date": "2026-08-11", "reason": "Fin leave request"
    })
    client.get("/logout")

    login(client, "managerdev@test.com", "pass12345")
    response = client.get("/manage")
    assert b"Dev leave request" in response.data
    assert b"Fin leave request" not in response.data
    client.get("/logout")

    login(client, "managerfin@test.com", "pass12345")
    response = client.get("/manage")
    assert b"Fin leave request" in response.data
    assert b"Dev leave request" not in response.data


def test_cannot_invite_with_manager_from_different_department(client):
    register(client, "Head Dev2", "headdev2@test.com", "pass12345", "Head of Practice", "Development")
    with client.application.app_context():
        from app import Organization, OrgRole, OrgPractice, db
        head_dev2 = User.query.filter_by(email="headdev2@test.com").first()
        head_dev2_id = head_dev2.id
        head_dev2.role = "Admin"

        org = Organization.query.first()
        employee_role = OrgRole(organization_id=org.id, title="Employee", level=1)
        db.session.add(employee_role)
        finance_dept = OrgPractice(organization_id=org.id, name="Finance")
        db.session.add(finance_dept)
        db.session.commit()
        employee_role_id = employee_role.id
        finance_dept_id = finance_dept.id

    login(client, "headdev2@test.com", "pass12345")

    response = client.post("/invite", data={
        "name": "Sneaky Employee",
        "email": "sneaky@test.com",
        "org_role_id": employee_role_id,
        "org_practice_id": finance_dept_id,
        "manager_id": head_dev2_id
    })

    assert response.status_code == 400

    with client.application.app_context():
        from app import Invite
        assert Invite.query.filter_by(email="sneaky@test.com").first() is None


def test_holidays_page_requires_admin_role(client):
    register(client, "Regular Employee2", "regular2@test.com", "pass12345", "Employee")
    login(client, "regular2@test.com", "pass12345")

    response = client.get("/holidays")
    assert response.status_code == 403


def test_admin_can_add_and_view_holidays(client):
    register(client, "HR Admin", "hradmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization
        org = Organization(name="Test Org")
        db.session.add(org)
        db.session.commit()
        org_id = org.id

        admin = User.query.filter_by(email="hradmin@test.com").first()
        admin.role = "Admin"
        admin.organization_id = org_id
        db.session.commit()
    login(client, "hradmin@test.com", "pass12345")

    response = client.post("/holidays", data={
        "date": "2026-08-15",
        "name": "Independence Day"
    })

    assert response.status_code == 200
    assert b"Independence Day" in response.data

    with client.application.app_context():
        from app import Holiday
        saved = Holiday.query.filter_by(name="Independence Day").first()
        assert saved is not None
        assert saved.date == "2026-08-15"
        assert saved.organization_id == org_id


def test_holiday_excluded_from_business_day_count(client):
    register(client, "HR Admin2", "hradmin2@test.com", "pass12345", "Employee")
    with client.application.app_context():
        admin = User.query.filter_by(email="hradmin2@test.com").first()
        admin.role = "Admin"
        db.session.commit()
    login(client, "hradmin2@test.com", "pass12345")
    client.post("/holidays", data={
        "date": "2026-08-19",
        "name": "Test Holiday"
    })
    client.get("/logout")

    register(client, "Holiday Tester", "holidaytest@test.com", "pass12345", "Employee")
    login(client, "holidaytest@test.com", "pass12345")

    # Mon Aug 17 -> Wed Aug 19 (2026). Normally 3 business days,
    # but Aug 19 is now a holiday, so it should count as 2.
    response = client.post("/apply", data={
        "leave_type": "Casual",
        "start_date": "2026-08-17",
        "end_date": "2026-08-19",
        "reason": "Testing holiday exclusion"
    }, follow_redirects=True)

    assert b">2<" in response.data


def test_cannot_invite_with_role_from_different_organization(client):
    register(client, "Some Admin", "someadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization, OrgRole, db
        admin = User.query.filter_by(email="someadmin@test.com").first()
        admin.role = "Admin"
        db.session.commit()

        other_org = Organization(name="Other Org")
        db.session.add(other_org)
        db.session.commit()
        other_role = OrgRole(organization_id=other_org.id, title="Foreign Role", level=2)
        db.session.add(other_role)
        db.session.commit()
        other_role_id = other_role.id

    login(client, "someadmin@test.com", "pass12345")

    response = client.post("/invite", data={
        "name": "Sneaky Employee",
        "email": "sneaky@test.com",
        "org_role_id": other_role_id
    })
    assert response.status_code == 400

    with client.application.app_context():
        from app import Invite
        assert Invite.query.filter_by(email="sneaky@test.com").first() is None


def test_existing_admin_can_promote_another_user(client):
    register(client, "Real Admin", "realadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        admin_user = User.query.filter_by(email="realadmin@test.com").first()
        admin_user.role = "Admin"
        db.session.commit()

    register(client, "Future Admin", "futureadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        future_admin_id = User.query.filter_by(email="futureadmin@test.com").first().id

    login(client, "realadmin@test.com", "pass12345")
    response = client.post(f"/users/{future_admin_id}/promote-admin")
    assert response.status_code == 302

    with client.application.app_context():
        promoted = db.session.get(User, future_admin_id)
        assert promoted.role == "Admin"


@pytest.mark.parametrize("action", ["promote-admin", "update", "deactivate"])
def test_non_admin_cannot_change_users(client, action):
    register(client, "Target User", "targetuser@test.com", "pass12345", "Employee")
    register(client, "Regular User", "regularuser@test.com", "pass12345", "Employee")
    with client.application.app_context():
        target_id = User.query.filter_by(email="targetuser@test.com").first().id

    login(client, "regularuser@test.com", "pass12345")
    response = client.post(f"/users/{target_id}/{action}", data={
        "email": "hacked@test.com",
        "org_role_id": 1
    })
    assert response.status_code == 403

    with client.application.app_context():
        target = db.session.get(User, target_id)
        assert target.role == "Employee"
        assert target.email == "targetuser@test.com"
        assert target.is_active is True


def test_duplicate_email_registration_rejected(client):
    register(client, "First User", "duplicate@test.com", "pass12345", "Employee")

    response = register(client, "Second User", "duplicate@test.com", "pass12345", "Employee")
    assert response.status_code == 400

    with client.application.app_context():
        matching_users = User.query.filter_by(email="duplicate@test.com").all()
        assert len(matching_users) == 1
        assert matching_users[0].name == "First User"


def test_promote_super_admin_cli(client):
    register(client, "Promote Test", "promotetest@test.com", "pass12345", "Employee")

    runner = client.application.test_cli_runner()
    runner.invoke(args=["promote-super-admin"], input="promotetest@test.com\n")

    with client.application.app_context():
        promoted = User.query.filter_by(email="promotetest@test.com").first()
        assert promoted.is_super_admin is True
        assert promoted.organization_id is None


def test_super_admin_can_create_organization(client):
    register(client, "Super Test", "supertest@test.com", "pass12345", "Employee")
    with client.application.app_context():
        user = User.query.filter_by(email="supertest@test.com").first()
        user.is_super_admin = True
        user.organization_id = None
        db.session.commit()

    login(client, "supertest@test.com", "pass12345")

    response = client.post("/super-admin/organizations/new", data={
        "name": "Acme Corp",
        "short_name": "acme",
        "industry": "Healthcare",
        "subscription_type": "Monthly",
        "subscription_status": "Trial"
    })

    assert response.status_code == 302
    assert "/setup" in response.location

    with client.application.app_context():
        from app import Organization
        org = Organization.query.filter_by(name="Acme Corp").first()
        assert org is not None
        assert org.industry == "Healthcare"
        assert org.subscription_type == "Monthly"


@pytest.mark.parametrize("path, data", [
    ("/super-admin/organizations/new", {"name": "Sneaky Org"}),
    ("/super-admin/admins/new", {"organization_id": "{org_id}", "name": "Sneaky Admin", "email": "sneakyadmin@test.com",
                                 "password": "pass12345", "confirm_password": "pass12345"}),
    ("/super-admin/organizations/{org_id}/toggle-active", {}),
    ("/super-admin/organizations/{org_id}/edit", {"name": "Hacked Name"}),
    ("/super-admin/organizations/{org_id}/roles", {"title": "Sneaky Role", "level": "5"}),
    ("/super-admin/organizations/{org_id}/practices", {"name": "Sneaky Dept"}),
])
def test_org_admin_cannot_use_super_admin_pages(client, path, data):
    register(client, "Regular Admin", "regularadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        admin = User.query.filter_by(email="regularadmin@test.com").first()
        admin.role = "Admin"
        org_id = admin.organization_id
        db.session.commit()
    login(client, "regularadmin@test.com", "pass12345")

    filled = {key: value.format(org_id=org_id) for key, value in data.items()}
    response = client.post(path.format(org_id=org_id), data=filled)
    assert response.status_code == 403

    with client.application.app_context():
        from app import Organization
        org = db.session.get(Organization, org_id)
        assert org.name == "Test Org"
        assert org.is_active is True
        assert Organization.query.count() == 1
        assert User.query.filter_by(email="sneakyadmin@test.com").first() is None


def test_super_admin_can_create_org_admin(client):
    register(client, "Super Test2", "supertest2@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization
        super_user = User.query.filter_by(email="supertest2@test.com").first()
        super_user.is_super_admin = True
        super_user.organization_id = None
        db.session.commit()

        org = Organization(name="Test Org For Admin")
        db.session.add(org)
        db.session.commit()
        org_id = org.id

    login(client, "supertest2@test.com", "pass12345")

    response = client.post("/super-admin/admins/new", data={
        "organization_id": org_id,
        "name": "Org Admin One",
        "email": "orgadmin1@test.com",
        "password": "pass12345",
        "confirm_password": "pass12345"
    })

    assert response.status_code == 302

    with client.application.app_context():
        created_admin = User.query.filter_by(email="orgadmin1@test.com").first()
        assert created_admin is not None
        assert created_admin.role == "Admin"
        assert created_admin.organization_id == org_id


def test_super_admin_can_toggle_organization_active(client):
    register(client, "Super Test3", "supertest3@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization
        super_user = User.query.filter_by(email="supertest3@test.com").first()
        super_user.is_super_admin = True
        super_user.organization_id = None
        db.session.commit()

        org = Organization(name="Toggle Test Org")
        db.session.add(org)
        db.session.commit()
        org_id = org.id
        assert org.is_active is True

    login(client, "supertest3@test.com", "pass12345")

    response = client.post(f"/super-admin/organizations/{org_id}/toggle-active")
    assert response.status_code == 302

    with client.application.app_context():
        from app import Organization
        toggled_org = db.session.get(Organization, org_id)
        assert toggled_org.is_active is False

    response = client.post(f"/super-admin/organizations/{org_id}/toggle-active")
    assert response.status_code == 302

    with client.application.app_context():
        from app import Organization
        toggled_back = db.session.get(Organization, org_id)
        assert toggled_back.is_active is True


def test_duplicate_organization_name_rejected_on_create(client):
    register(client, "Super Test5", "supertest5@test.com", "pass12345", "Employee")
    with client.application.app_context():
        user = User.query.filter_by(email="supertest5@test.com").first()
        user.is_super_admin = True
        user.organization_id = None
        db.session.commit()

    login(client, "supertest5@test.com", "pass12345")

    client.post("/super-admin/organizations/new", data={"name": "Duplicate Org", "short_name": "dup"})
    response = client.post("/super-admin/organizations/new", data={"name": "Duplicate Org", "short_name": "dup2"})
    assert response.status_code == 400

    with client.application.app_context():
        from app import Organization
        matching = Organization.query.filter_by(name="Duplicate Org").all()
        assert len(matching) == 1


def test_duplicate_organization_name_rejected_on_edit(client):
    register(client, "Super Test6", "supertest6@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization
        user = User.query.filter_by(email="supertest6@test.com").first()
        user.is_super_admin = True
        user.organization_id = None
        db.session.commit()

        org_a = Organization(name="Org A")
        org_b = Organization(name="Org B")
        db.session.add_all([org_a, org_b])
        db.session.commit()
        org_b_id = org_b.id

    login(client, "supertest6@test.com", "pass12345")

    response = client.post(f"/super-admin/organizations/{org_b_id}/edit", data={"name": "Org A", "short_name": "orgb"})
    assert response.status_code == 400

    with client.application.app_context():
        from app import Organization
        unchanged = db.session.get(Organization, org_b_id)
        assert unchanged.name == "Org B"


def test_super_admin_can_add_and_delete_org_role(client):
    register(client, "Super Test8", "supertest8@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization
        user = User.query.filter_by(email="supertest8@test.com").first()
        user.is_super_admin = True
        user.organization_id = None
        db.session.commit()

        org = Organization(name="Role Test Org")
        db.session.add(org)
        db.session.commit()
        org_id = org.id

    login(client, "supertest8@test.com", "pass12345")

    response = client.post(f"/super-admin/organizations/{org_id}/roles", data={
        "title": "Team Lead",
        "level": "2"
    })
    assert response.status_code == 302

    with client.application.app_context():
        from app import OrgRole
        role = OrgRole.query.filter_by(organization_id=org_id, title="Team Lead").first()
        assert role is not None
        assert role.level == 2
        role_id = role.id

    response = client.post(f"/super-admin/organizations/{org_id}/roles/{role_id}/delete")
    assert response.status_code == 302

    with client.application.app_context():
        from app import OrgRole
        assert db.session.get(OrgRole, role_id) is None


def test_super_admin_can_add_and_delete_org_practice(client):
    register(client, "Super Test9", "supertest9@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization
        user = User.query.filter_by(email="supertest9@test.com").first()
        user.is_super_admin = True
        user.organization_id = None
        db.session.commit()

        org = Organization(name="Practice Test Org")
        db.session.add(org)
        db.session.commit()
        org_id = org.id

    login(client, "supertest9@test.com", "pass12345")

    response = client.post(f"/super-admin/organizations/{org_id}/practices", data={"name": "Product"})
    assert response.status_code == 302

    with client.application.app_context():
        from app import OrgPractice
        practice = OrgPractice.query.filter_by(organization_id=org_id, name="Product").first()
        assert practice is not None
        practice_id = practice.id

    response = client.post(f"/super-admin/organizations/{org_id}/practices/{practice_id}/delete")
    assert response.status_code == 302

    with client.application.app_context():
        from app import OrgPractice
        assert db.session.get(OrgPractice, practice_id) is None


def test_super_admin_can_edit_organization(client):
    register(client, "Super Test4", "supertest4@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization
        super_user = User.query.filter_by(email="supertest4@test.com").first()
        super_user.is_super_admin = True
        super_user.organization_id = None
        db.session.commit()

        org = Organization(name="Edit Test Org", subscription_status="Trial")
        db.session.add(org)
        db.session.commit()
        org_id = org.id

    login(client, "supertest4@test.com", "pass12345")

    response = client.post(f"/super-admin/organizations/{org_id}/edit", data={
        "name": "Edit Test Org",
        "short_name": "edittest",
        "subscription_status": "Active",
        "employee_count": "75"
    })
    assert response.status_code == 302

    with client.application.app_context():
        from app import Organization
        updated_org = db.session.get(Organization, org_id)
        assert updated_org.subscription_status == "Active"
        assert updated_org.employee_count == 75


def test_register_with_invalid_token_shows_invalid_page(client):
    response = client.get("/register?invite=not-a-real-token")
    assert response.status_code == 400


def test_register_with_used_invite_rejected(client):
    register(client, "Used Invite Test", "usedinvite@test.com", "pass12345", "Employee")

    with client.application.app_context():
        from app import Invite
        used_invite = Invite.query.filter_by(email="usedinvite@test.com").first()
        token = used_invite.token
        assert used_invite.used is True

    response = client.get(f"/register?invite={token}")
    assert response.status_code == 400


def test_register_with_expired_invite_rejected(client):
    with client.application.app_context():
        from app import Organization, OrgRole, Invite, db
        from datetime import datetime, timedelta
        import secrets as secrets_module

        org = Organization(name="Expired Test Org")
        db.session.add(org)
        db.session.commit()

        expired_role = OrgRole(organization_id=org.id, title="Employee", level=1)
        db.session.add(expired_role)
        db.session.commit()

        expired_token = secrets_module.token_urlsafe(16)
        expired_invite = Invite(
            token=expired_token,
            organization_id=org.id,
            expires_at=datetime.utcnow() - timedelta(days=1),
            name="Expired Test",
            email="expiredtest@test.com",
            org_role_id=expired_role.id
        )
        db.session.add(expired_invite)
        db.session.commit()

    response = client.get(f"/register?invite={expired_token}")
    assert response.status_code == 400

def test_invite_creation_works_even_without_email_configured(client):
    register(client, "Email Test Admin", "emailtestadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization, OrgRole
        admin = User.query.filter_by(email="emailtestadmin@test.com").first()
        admin.role = "Admin"
        db.session.commit()

        org = Organization.query.get(admin.organization_id)
        test_role = OrgRole(organization_id=org.id, title="Test Role", level=1)
        db.session.add(test_role)
        db.session.commit()
        role_id = test_role.id

    login(client, "emailtestadmin@test.com", "pass12345")

    response = client.post("/invite", data={
        "name": "New Hire",
        "email": "newhire@test.com",
        "org_role_id": role_id
    })

    assert response.status_code == 200
    assert b"Invite link created" in response.data

    with client.application.app_context():
        from app import Invite
        invite = Invite.query.filter_by(email="newhire@test.com").first()
        assert invite is not None

def test_cannot_invite_with_manager_at_lower_or_equal_level(client):
    register(client, "Level Test Admin", "leveltestadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization, OrgRole, User as UserModel, db
        admin = User.query.filter_by(email="leveltestadmin@test.com").first()
        admin.role = "Admin"
        org_id = admin.organization_id
        db.session.commit()

        junior_role = OrgRole(organization_id=org_id, title="Junior", level=1)
        senior_role = OrgRole(organization_id=org_id, title="Senior", level=2)
        db.session.add_all([junior_role, senior_role])
        db.session.commit()

        junior_user = UserModel(
            name="Existing Junior",
            email="existingjunior@test.com",
            password_hash="fake",
            role="Employee",
            organization_id=org_id,
            org_role_id=junior_role.id
        )
        db.session.add(junior_user)
        db.session.commit()
        junior_user_id = junior_user.id
        senior_role_id = senior_role.id

    login(client, "leveltestadmin@test.com", "pass12345")

    response = client.post("/invite", data={
        "name": "New Senior",
        "email": "newsenior@test.com",
        "org_role_id": senior_role_id,
        "manager_id": junior_user_id
    })
    assert response.status_code == 400

    with client.application.app_context():
        from app import Invite
        assert Invite.query.filter_by(email="newsenior@test.com").first() is None

def test_home_redirects_manager_to_manage_page(client):
    register(client, "Notify Manager", "notifymanager@test.com", "pass12345", "Manager")
    login(client, "notifymanager@test.com", "pass12345")

    register(client, "Notify Employee", "notifyemployee@test.com", "pass12345", "Employee")
    with client.application.app_context():
        manager = User.query.filter_by(email="notifymanager@test.com").first()
        employee = User.query.filter_by(email="notifyemployee@test.com").first()
        employee.manager_id = manager.id
        db.session.commit()

    login(client, "notifymanager@test.com", "pass12345")
    response = client.get("/")
    assert response.status_code == 302
    assert "/manage" in response.location


def test_admin_can_update_user_details(client):
    register(client, "Update Admin", "updateadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization, OrgRole, OrgPractice, db
        admin = User.query.filter_by(email="updateadmin@test.com").first()
        admin.role = "Admin"
        org_id = admin.organization_id
        db.session.commit()

        junior_role = OrgRole(organization_id=org_id, title="Junior", level=1)
        senior_role = OrgRole(organization_id=org_id, title="Senior", level=2)
        dept = OrgPractice(organization_id=org_id, name="Ops")
        db.session.add_all([junior_role, senior_role, dept])
        db.session.commit()
        senior_role_id = senior_role.id
        dept_id = dept.id

    register(client, "Update Target", "updatetarget@test.com", "pass12345", "Employee")
    with client.application.app_context():
        target = User.query.filter_by(email="updatetarget@test.com").first()
        target_id = target.id

    login(client, "updateadmin@test.com", "pass12345")

    response = client.post(f"/users/{target_id}/update", data={
        "email": "newemail@test.com",
        "org_role_id": senior_role_id,
        "org_practice_id": dept_id
    })
    assert response.status_code == 302

    with client.application.app_context():
        updated = db.session.get(User, target_id)
        assert updated.email == "newemail@test.com"
        assert updated.org_role_id == senior_role_id
        assert updated.org_practice_id == dept_id


def test_promotion_preserves_existing_reports(client):
    register(client, "Promo Admin", "promoadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization, OrgRole, db
        admin = User.query.filter_by(email="promoadmin@test.com").first()
        admin.role = "Admin"
        org_id = admin.organization_id
        db.session.commit()

        junior_role = OrgRole(organization_id=org_id, title="Junior", level=1)
        senior_role = OrgRole(organization_id=org_id, title="Senior", level=2)
        db.session.add_all([junior_role, senior_role])
        db.session.commit()
        junior_role_id = junior_role.id
        senior_role_id = senior_role.id

    register(client, "Being Promoted", "beingpromoted@test.com", "pass12345", "Employee")
    with client.application.app_context():
        promoted_user = User.query.filter_by(email="beingpromoted@test.com").first()
        promoted_user.org_role_id = junior_role_id
        promoted_id = promoted_user.id
        db.session.commit()

    register(client, "Existing Report", "existingreport@test.com", "pass12345", "Employee")
    with client.application.app_context():
        report = User.query.filter_by(email="existingreport@test.com").first()
        report.manager_id = promoted_id
        report_id = report.id
        db.session.commit()

    login(client, "promoadmin@test.com", "pass12345")

    response = client.post(f"/users/{promoted_id}/update", data={
        "email": "beingpromoted@test.com",
        "org_role_id": senior_role_id
    })
    assert response.status_code == 302

    with client.application.app_context():
        still_reporting = db.session.get(User, report_id)
        assert still_reporting.manager_id == promoted_id


def test_forgot_password_shows_same_message_regardless_of_email(client):
    register(client, "Real Person", "someone@test.com", "pass12345", "Employee")
    client.get("/logout")

    response_real = client.post("/forgot-password", data={"email": "someone@test.com"})
    response_fake = client.post("/forgot-password", data={"email": "doesnotexist@test.com"})
    assert response_real.status_code == 200
    assert response_fake.status_code == 200
    assert response_real.data == response_fake.data


def test_reset_password_token_cannot_be_reused(client):
    register(client, "Reuse Test User", "reusetestuser@test.com", "pass12345", "Employee")
    client.post("/forgot-password", data={"email": "reusetestuser@test.com"})

    with client.application.app_context():
        from app import PasswordReset
        reset = PasswordReset.query.join(User).filter(User.email == "reusetestuser@test.com").first()
        token = reset.token

    client.post("/reset-password", data={
        "token": token,
        "password": "firstpassword123",
        "confirm_password": "firstpassword123"
    })

    response = client.get(f"/reset-password?token={token}")
    assert response.status_code == 400


def test_reset_password_with_invalid_token_rejected(client):
    response = client.get("/reset-password?token=not-a-real-token")
    assert response.status_code == 400


def setup_admin_and_user_in_other_org(client):
    register(client, "Org A Admin", "orgaadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization, OrgRole, db
        admin = User.query.filter_by(email="orgaadmin@test.com").first()
        admin.role = "Admin"
        own_role = OrgRole(organization_id=admin.organization_id, title="Own Role", level=1)
        db.session.add(own_role)

        other_org = Organization(name="Org B")
        db.session.add(other_org)
        db.session.commit()

        outsider = User(
            name="Org B User",
            email="orgbuser@test.com",
            password_hash="not-used",
            role="Employee",
            organization_id=other_org.id
        )
        db.session.add(outsider)
        db.session.commit()
        return outsider.id, own_role.id


def test_admin_cannot_promote_user_in_other_organization(client):
    outsider_id, _ = setup_admin_and_user_in_other_org(client)
    login(client, "orgaadmin@test.com", "pass12345")

    response = client.post(f"/users/{outsider_id}/promote-admin")
    assert response.status_code == 404

    with client.application.app_context():
        assert db.session.get(User, outsider_id).role == "Employee"


def test_admin_cannot_update_user_in_other_organization(client):
    outsider_id, own_role_id = setup_admin_and_user_in_other_org(client)
    login(client, "orgaadmin@test.com", "pass12345")

    response = client.post(f"/users/{outsider_id}/update", data={
        "email": "hijacked@test.com",
        "org_role_id": own_role_id
    })
    assert response.status_code == 404

    with client.application.app_context():
        assert db.session.get(User, outsider_id).email == "orgbuser@test.com"


def test_admin_cannot_reassign_user_in_other_organization(client):
    outsider_id, _ = setup_admin_and_user_in_other_org(client)
    with client.application.app_context():
        admin_id = User.query.filter_by(email="orgaadmin@test.com").first().id
    login(client, "orgaadmin@test.com", "pass12345")

    response = client.post(f"/users/{outsider_id}/reassign", data={"manager_id": admin_id})
    assert response.status_code == 404

    with client.application.app_context():
        assert db.session.get(User, outsider_id).manager_id is None


def test_admin_cannot_set_manager_from_other_organization(client):
    outsider_id, own_role_id = setup_admin_and_user_in_other_org(client)
    register(client, "Own Employee", "ownemployee@test.com", "pass12345", "Employee")
    with client.application.app_context():
        own_employee_id = User.query.filter_by(email="ownemployee@test.com").first().id
    login(client, "orgaadmin@test.com", "pass12345")

    response = client.post(f"/users/{own_employee_id}/update", data={
        "email": "ownemployee@test.com",
        "org_role_id": own_role_id,
        "manager_id": outsider_id
    })
    assert response.status_code == 400

    response = client.post("/invite", data={
        "name": "New Hire",
        "email": "newhire@test.com",
        "org_role_id": own_role_id,
        "manager_id": outsider_id
    })
    assert response.status_code == 400

    with client.application.app_context():
        from app import Invite
        assert db.session.get(User, own_employee_id).manager_id is None
        assert Invite.query.filter_by(email="newhire@test.com").first() is None


def setup_two_org_admins(client):
    register(client, "Org A HR", "orgahr@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization
        admin_a = User.query.filter_by(email="orgahr@test.com").first()
        admin_a.role = "Admin"

        org_b = Organization(name="Org B")
        db.session.add(org_b)
        db.session.commit()

        from werkzeug.security import generate_password_hash
        admin_b = User(
            name="Org B HR",
            email="orgbhr@test.com",
            password_hash=generate_password_hash("pass12345"),
            role="Admin",
            organization_id=org_b.id
        )
        db.session.add(admin_b)
        db.session.commit()


def test_holidays_page_only_shows_own_organization_holidays(client):
    setup_two_org_admins(client)

    login(client, "orgbhr@test.com", "pass12345")
    client.post("/holidays", data={"date": "2027-01-26", "name": "Org B Only Holiday"})
    client.get("/logout")

    login(client, "orgahr@test.com", "pass12345")
    response = client.get("/holidays")
    assert b"Org B Only Holiday" not in response.data


def test_two_organizations_can_add_holiday_on_same_date(client):
    setup_two_org_admins(client)

    login(client, "orgahr@test.com", "pass12345")
    response = client.post("/holidays", data={"date": "2027-01-01", "name": "New Year A"})
    assert response.status_code == 200
    client.get("/logout")

    login(client, "orgbhr@test.com", "pass12345")
    response = client.post("/holidays", data={"date": "2027-01-01", "name": "New Year B"})
    assert response.status_code == 200

    with client.application.app_context():
        from app import Holiday
        assert Holiday.query.filter_by(date="2027-01-01").count() == 2


def test_duplicate_holiday_date_in_same_organization_rejected(client):
    setup_two_org_admins(client)
    login(client, "orgahr@test.com", "pass12345")

    client.post("/holidays", data={"date": "2027-01-01", "name": "New Year"})
    response = client.post("/holidays", data={"date": "2027-01-01", "name": "New Year again"})
    assert response.status_code == 400


def test_other_organization_holiday_not_excluded_from_business_days(client):
    setup_two_org_admins(client)

    login(client, "orgbhr@test.com", "pass12345")
    client.post("/holidays", data={"date": "2026-08-19", "name": "Org B Holiday"})
    client.get("/logout")

    register(client, "Org A Employee", "orgaemployee@test.com", "pass12345", "Employee")
    login(client, "orgaemployee@test.com", "pass12345")

    # Mon Aug 17 -> Wed Aug 19 (2026). Aug 19 is only a holiday in Org B,
    # so for an Org A employee it is still 3 business days.
    response = client.post("/apply", data={
        "leave_type": "Casual",
        "start_date": "2026-08-17",
        "end_date": "2026-08-19",
        "reason": "Testing holiday isolation"
    }, follow_redirects=True)

    assert b">3<" in response.data


def submit_request_for_manager(client):
    register(client, "Twice Employee", "twiceemp@test.com", "pass12345", "Employee")
    register(client, "Twice Manager", "twicemgr@test.com", "pass12345", "Manager")
    with client.application.app_context():
        manager_id = User.query.filter_by(email="twicemgr@test.com").first().id
        employee = User.query.filter_by(email="twiceemp@test.com").first()
        employee.manager_id = manager_id
        db.session.commit()

    login(client, "twiceemp@test.com", "pass12345")
    client.post("/apply", data={
        "leave_type": "Annual",
        "start_date": "2026-08-03",
        "end_date": "2026-08-05",
        "reason": "Vacation"
    })
    client.get("/logout")

    login(client, "twicemgr@test.com", "pass12345")
    with client.application.app_context():
        return LeaveRequest.query.filter_by(status="Pending").first().id


def test_request_cannot_be_approved_twice(client):
    request_id = submit_request_for_manager(client)

    first = client.post(f"/manage/{request_id}/approve", data={"comment": "OK"})
    assert first.status_code == 302
    second = client.post(f"/manage/{request_id}/approve", data={"comment": "OK again"})
    assert second.status_code == 400

    with client.application.app_context():
        employee = User.query.filter_by(email="twiceemp@test.com").first()
        assert employee.leave_balance == 21
        assert db.session.get(LeaveRequest, request_id).manager_comment == "OK"


def test_approved_request_cannot_then_be_rejected(client):
    request_id = submit_request_for_manager(client)

    client.post(f"/manage/{request_id}/approve", data={"comment": "OK"})
    response = client.post(f"/manage/{request_id}/reject", data={"comment": "Changed my mind"})
    assert response.status_code == 400

    with client.application.app_context():
        assert db.session.get(LeaveRequest, request_id).status == "Approved"


def test_rejected_request_cannot_then_be_approved(client):
    request_id = submit_request_for_manager(client)

    client.post(f"/manage/{request_id}/reject", data={"comment": "Team is short-staffed"})
    response = client.post(f"/manage/{request_id}/approve", data={"comment": "Actually yes"})
    assert response.status_code == 400

    with client.application.app_context():
        employee = User.query.filter_by(email="twiceemp@test.com").first()
        assert employee.leave_balance == 24
        rejected = db.session.get(LeaveRequest, request_id)
        assert rejected.status == "Rejected"
        assert rejected.manager_comment == "Team is short-staffed"


@pytest.fixture
def csrf_client(monkeypatch):
    # Same as client, but with CSRF protection switched on like in production
    monkeypatch.delenv("SMTP_EMAIL", raising=False)
    monkeypatch.delenv("SMTP_APP_PASSWORD", raising=False)

    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "WTF_CSRF_ENABLED": True
    })

    with app.test_client() as csrf_client:
        with app.app_context():
            db.create_all()
        yield csrf_client


def add_user_directly(csrf_client):
    # register() submits a form, which would itself need a token, so create the user in the database instead
    from werkzeug.security import generate_password_hash
    with csrf_client.application.app_context():
        db.session.add(User(
            name="Csrf User",
            email="csrfuser@test.com",
            password_hash=generate_password_hash("pass12345")
        ))
        db.session.commit()


def test_post_without_csrf_token_is_rejected(csrf_client):
    add_user_directly(csrf_client)

    response = csrf_client.post("/login", data={
        "email": "csrfuser@test.com",
        "password": "pass12345"
    })
    assert response.status_code == 400
    assert b"This form has expired" in response.data


def test_post_with_csrf_token_is_accepted(csrf_client):
    import re
    add_user_directly(csrf_client)

    page = csrf_client.get("/login")
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()

    response = csrf_client.post("/login", data={
        "email": "csrfuser@test.com",
        "password": "pass12345",
        "csrf_token": token
    })
    assert response.status_code == 302


def test_session_cookie_is_secure_httponly_and_lax(client):
    register(client, "Cookie User", "cookieuser@test.com", "pass12345", "Employee")
    response = login(client, "cookieuser@test.com", "pass12345")

    cookie_header = response.headers.get("Set-Cookie", "")
    assert "session=" in cookie_header
    assert "Secure" in cookie_header
    assert "HttpOnly" in cookie_header
    assert "SameSite=Lax" in cookie_header


def test_invite_link_uses_https_behind_nginx(client):
    register(client, "Proxy Admin", "proxyadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import OrgRole
        admin = User.query.filter_by(email="proxyadmin@test.com").first()
        admin.role = "Admin"
        role = OrgRole(organization_id=admin.organization_id, title="Proxy Role", level=1)
        db.session.add(role)
        db.session.commit()
        role_id = role.id

    login(client, "proxyadmin@test.com", "pass12345")

    # Nginx tells the app the visitor used https via this header
    response = client.post("/invite", data={
        "name": "Proxy Hire",
        "email": "proxyhire@test.com",
        "org_role_id": role_id
    }, headers={"X-Forwarded-Proto": "https"})

    assert b"https://localhost/register?invite=" in response.data


def test_app_starts_with_random_key_when_secret_key_missing(monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    app_one = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    app_two = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})

    assert app_one.config["SECRET_KEY"] != "dev-secret-key-change-later"
    assert len(app_one.config["SECRET_KEY"]) >= 32
    assert app_one.config["SECRET_KEY"] != app_two.config["SECRET_KEY"]


def test_app_uses_secret_key_from_environment(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "a-test-key-from-the-environment")
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    assert app.config["SECRET_KEY"] == "a-test-key-from-the-environment"


def make_admin_and_employee(client):
    register(client, "Deact Admin", "deactadmin@test.com", "pass12345", "Employee")
    register(client, "Deact Employee", "deactemp@test.com", "pass12345", "Employee")
    with client.application.app_context():
        admin = User.query.filter_by(email="deactadmin@test.com").first()
        admin.role = "Admin"
        db.session.commit()
        return User.query.filter_by(email="deactemp@test.com").first().id


def test_admin_can_deactivate_and_reactivate_user(client):
    employee_id = make_admin_and_employee(client)
    login(client, "deactadmin@test.com", "pass12345")

    response = client.post(f"/users/{employee_id}/deactivate")
    assert response.status_code == 302
    with client.application.app_context():
        assert db.session.get(User, employee_id).is_active is False

    response = client.post(f"/users/{employee_id}/reactivate")
    assert response.status_code == 302
    with client.application.app_context():
        assert db.session.get(User, employee_id).is_active is True


def test_deactivated_user_cannot_log_in(client):
    employee_id = make_admin_and_employee(client)
    with client.application.app_context():
        db.session.get(User, employee_id).is_active = False
        db.session.commit()

    response = login(client, "deactemp@test.com", "pass12345")
    assert response.status_code == 403
    assert b"deactivated" in response.data


def test_deactivated_user_is_logged_out_on_next_click(client):
    employee_id = make_admin_and_employee(client)
    login(client, "deactemp@test.com", "pass12345")
    assert client.get("/apply").status_code == 200

    with client.application.app_context():
        db.session.get(User, employee_id).is_active = False
        db.session.commit()

    response = client.get("/apply")
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_user_in_deactivated_organization_cannot_log_in(client):
    make_admin_and_employee(client)
    with client.application.app_context():
        from app import Organization
        employee = User.query.filter_by(email="deactemp@test.com").first()
        db.session.get(Organization, employee.organization_id).is_active = False
        db.session.commit()

    response = login(client, "deactemp@test.com", "pass12345")
    assert response.status_code == 403


def test_admin_cannot_deactivate_themselves(client):
    make_admin_and_employee(client)
    with client.application.app_context():
        admin_id = User.query.filter_by(email="deactadmin@test.com").first().id
    login(client, "deactadmin@test.com", "pass12345")

    response = client.post(f"/users/{admin_id}/deactivate")
    assert response.status_code == 400
    with client.application.app_context():
        assert db.session.get(User, admin_id).is_active is True


def test_cannot_deactivate_manager_with_active_team(client):
    employee_id = make_admin_and_employee(client)
    register(client, "Deact Manager", "deactmgr@test.com", "pass12345", "Manager")
    with client.application.app_context():
        manager = User.query.filter_by(email="deactmgr@test.com").first()
        manager_id = manager.id
        db.session.get(User, employee_id).manager_id = manager_id
        db.session.commit()
    login(client, "deactadmin@test.com", "pass12345")

    response = client.post(f"/users/{manager_id}/deactivate")
    assert response.status_code == 400
    with client.application.app_context():
        assert db.session.get(User, manager_id).is_active is True


def test_admin_cannot_deactivate_user_in_other_organization(client):
    outsider_id, _ = setup_admin_and_user_in_other_org(client)
    login(client, "orgaadmin@test.com", "pass12345")

    response = client.post(f"/users/{outsider_id}/deactivate")
    assert response.status_code == 404
    with client.application.app_context():
        assert db.session.get(User, outsider_id).is_active is True


def test_forgot_password_sends_nothing_for_deactivated_user(client):
    employee_id = make_admin_and_employee(client)
    with client.application.app_context():
        db.session.get(User, employee_id).is_active = False
        db.session.commit()

    response = client.post("/forgot-password", data={"email": "deactemp@test.com"})
    assert response.status_code == 200

    with client.application.app_context():
        from app import PasswordReset
        assert PasswordReset.query.filter_by(user_id=employee_id).first() is None


def test_deactivated_user_cannot_be_chosen_as_manager(client):
    employee_id = make_admin_and_employee(client)
    register(client, "Old Manager", "oldmgr@test.com", "pass12345", "Manager")
    with client.application.app_context():
        from app import OrgRole
        old_manager = User.query.filter_by(email="oldmgr@test.com").first()
        old_manager.is_active = False
        db.session.commit()
        old_manager_id = old_manager.id
        employee_role_id = OrgRole.query.filter_by(title="Employee").first().id
    login(client, "deactadmin@test.com", "pass12345")

    response = client.post(f"/users/{employee_id}/update", data={
        "email": "deactemp@test.com",
        "org_role_id": employee_role_id,
        "manager_id": old_manager_id
    })
    assert response.status_code == 400

    response = client.post("/invite", data={
        "name": "New Starter",
        "email": "newstarter@test.com",
        "org_role_id": employee_role_id,
        "manager_id": old_manager_id
    })
    assert response.status_code == 400


@pytest.fixture
def limited_client(monkeypatch):
    # Same as client, but with login rate limiting switched on like in production
    monkeypatch.delenv("SMTP_EMAIL", raising=False)
    monkeypatch.delenv("SMTP_APP_PASSWORD", raising=False)
    from app import limiter

    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "WTF_CSRF_ENABLED": False,
        "RATELIMIT_ENABLED": True
    })

    with app.test_client() as limited_client:
        with app.app_context():
            db.create_all()
            limiter.reset()
        yield limited_client


def test_login_blocked_after_too_many_attempts(limited_client):
    for attempt in range(10):
        response = login(limited_client, "nobody@test.com", "wrong-password")
        assert response.status_code == 401

    response = login(limited_client, "nobody@test.com", "wrong-password")
    assert response.status_code == 429
    assert b"Too many attempts" in response.data
    assert b'name="password"' in response.data

    # The login page itself can still be viewed
    assert limited_client.get("/login").status_code == 200


def test_forgot_password_limited_to_five_per_hour(limited_client):
    for attempt in range(5):
        response = limited_client.post("/forgot-password", data={"email": "someone@test.com"})
        assert response.status_code == 200

    response = limited_client.post("/forgot-password", data={"email": "someone@test.com"})
    assert response.status_code == 429


def test_wrong_password_stays_on_login_page_with_message(client):
    register(client, "Inline User", "inline@test.com", "pass12345", "Employee")

    response = login(client, "inline@test.com", "wrong-password")
    assert response.status_code == 401
    assert b"Invalid email or password." in response.data
    assert b'name="password"' in response.data
    assert b'value="inline@test.com"' in response.data


def test_register_password_mismatch_stays_on_form(client):
    with client.application.app_context():
        from app import Organization, OrgRole, Invite
        from datetime import datetime, timedelta
        org = Organization(name="Inline Org")
        db.session.add(org)
        db.session.commit()
        role = OrgRole(organization_id=org.id, title="Employee", level=1)
        db.session.add(role)
        db.session.commit()
        db.session.add(Invite(
            token="inline-token",
            organization_id=org.id,
            expires_at=datetime.utcnow() + timedelta(days=7),
            name="Inline Invitee",
            email="invitee@test.com",
            org_role_id=role.id
        ))
        db.session.commit()

    response = client.post("/register", data={
        "invite": "inline-token",
        "password": "pass12345",
        "confirm_password": "different123"
    })
    assert response.status_code == 400
    assert b"Passwords do not match." in response.data
    assert b"Activate account" in response.data


def test_reset_password_mismatch_stays_on_form(client):
    register(client, "Reset Inline", "resetinline@test.com", "pass12345", "Employee")
    client.post("/forgot-password", data={"email": "resetinline@test.com"})
    with client.application.app_context():
        from app import PasswordReset
        token = PasswordReset.query.first().token

    response = client.post("/reset-password", data={
        "token": token,
        "password": "newpass123",
        "confirm_password": "different123"
    })
    assert response.status_code == 400
    assert b"Passwords do not match." in response.data
    assert b"Reset password" in response.data


# ---- Batch 1: login on the first screen, fewer logins ----

def test_logged_out_home_shows_login_form(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b'name="email"' in response.data
    assert b'name="password"' in response.data
    assert b'action="/login"' in response.data


def test_login_from_home_form_works(client):
    register(client, "Home Login User", "homelogin@test.com", "pass12345", "Employee")
    client.get("/logout")

    response = login(client, "homelogin@test.com", "pass12345")
    assert response.status_code == 302
    assert response.location == "/"
    home = client.get("/")
    assert b"Hi Home Login User" in home.data


def test_logout_goes_to_login_page(client):
    register(client, "Logout User", "logoutuser@test.com", "pass12345", "Employee")

    response = client.get("/logout")
    assert response.status_code == 302
    assert response.location == "/login"
    assert client.get("/apply").status_code == 302


def test_login_page_redirects_home_when_already_logged_in(client):
    register(client, "Already In", "alreadyin@test.com", "pass12345", "Employee")
    login(client, "alreadyin@test.com", "pass12345")

    response = client.get("/login")
    assert response.status_code == 302
    assert response.location == "/"


def test_register_logs_user_in_straight_away(client):
    response = register(client, "New Joiner", "newjoiner@test.com", "pass12345", "Employee")
    assert response.status_code == 302
    assert response.location == "/"

    # No second login needed: a login-only page opens right away
    assert client.get("/apply").status_code == 200


def test_reset_password_changes_password_and_logs_user_in(client):
    register(client, "Reset Auto", "resetauto@test.com", "pass12345", "Employee")
    client.get("/logout")
    client.post("/forgot-password", data={"email": "resetauto@test.com"})

    with client.application.app_context():
        from app import PasswordReset
        token = PasswordReset.query.join(User).filter(User.email == "resetauto@test.com").first().token

    response = client.post("/reset-password", data={
        "token": token,
        "password": "brandnew123",
        "confirm_password": "brandnew123"
    })
    assert response.status_code == 302
    assert response.location == "/"
    assert client.get("/apply").status_code == 200

    # The new password works for the next login, and the old one does not
    client.get("/logout")
    assert login(client, "resetauto@test.com", "pass12345").status_code == 401
    response = login(client, "resetauto@test.com", "brandnew123")
    assert response.status_code == 302
    assert response.location == "/"


def test_reset_password_does_not_log_in_deactivated_user(client):
    register(client, "Reset Deactivated", "resetdeact@test.com", "pass12345", "Employee")
    client.get("/logout")
    client.post("/forgot-password", data={"email": "resetdeact@test.com"})

    with client.application.app_context():
        from app import PasswordReset
        reset = PasswordReset.query.join(User).filter(User.email == "resetdeact@test.com").first()
        token = reset.token
        reset.user.is_active = False
        db.session.commit()

    response = client.post("/reset-password", data={
        "token": token,
        "password": "brandnew123",
        "confirm_password": "brandnew123"
    })
    assert response.status_code == 302
    assert response.location == "/login"
    assert client.get("/apply").status_code == 302


# ---- Batch 2: employee home page ----

def apply_for(client, start, end, reason, follow=False):
    return client.post("/apply", data={
        "leave_type": "Casual",
        "start_date": start,
        "end_date": end,
        "reason": reason
    }, follow_redirects=follow)


def test_employee_home_shows_apply_form_and_my_requests(client):
    register(client, "Home Page User", "homepage@test.com", "pass12345", "Employee")
    apply_for(client, "2026-08-03", "2026-08-04", "Home page leave")

    response = client.get("/")
    assert response.status_code == 200
    assert b'action="/apply"' in response.data
    assert b"My requests" in response.data
    assert b"2026-08-03" in response.data


def test_apply_returns_home_with_banner_naming_manager(client):
    register(client, "Banner Manager", "bannermgr@test.com", "pass12345", "Manager")
    with client.application.app_context():
        manager_id = User.query.filter_by(email="bannermgr@test.com").first().id
    register(client, "Banner Employee", "banneremp@test.com", "pass12345", "Employee", manager_id=manager_id)

    response = apply_for(client, "2026-08-03", "2026-08-05", "Banner leave")
    assert response.status_code == 302
    assert response.location == "/"

    home = client.get("/")
    assert b"Request sent to Banner Manager for 3 business days." in home.data
    # The banner shows once only
    assert b"Request sent to" not in client.get("/").data


def test_not_enough_balance_stays_on_form_with_dates_kept(client):
    register(client, "Low Balance", "lowbalance@test.com", "pass12345", "Employee")
    with client.application.app_context():
        user = User.query.filter_by(email="lowbalance@test.com").first()
        user.leave_balance = 1
        db.session.commit()

    response = apply_for(client, "2026-08-03", "2026-08-05", "Too long")
    assert response.status_code == 400
    assert b"Not enough balance: this needs 3 business days and you have 1 left." in response.data
    assert b'value="2026-08-03"' in response.data
    assert b'value="2026-08-05"' in response.data
    assert b'value="Too long"' in response.data
    with client.application.app_context():
        assert LeaveRequest.query.filter_by(reason="Too long").first() is None


def test_end_before_start_shows_message_on_form(client):
    register(client, "Date Order", "dateorder@test.com", "pass12345", "Employee")

    response = apply_for(client, "2026-08-10", "2026-08-05", "Backwards")
    assert response.status_code == 400
    assert b"The end date can&#39;t be before the start date." in response.data
    assert b'value="2026-08-10"' in response.data
    with client.application.app_context():
        assert LeaveRequest.query.filter_by(reason="Backwards").first() is None


def test_weekend_only_request_rejected(client):
    register(client, "Weekend Only", "weekendonly@test.com", "pass12345", "Employee")

    # Sat Aug 8 -> Sun Aug 9 (2026)
    response = apply_for(client, "2026-08-08", "2026-08-09", "Weekend only")
    assert response.status_code == 400
    assert b"all weekends or holidays" in response.data
    with client.application.app_context():
        assert LeaveRequest.query.filter_by(reason="Weekend only").first() is None


def test_my_requests_listed_newest_first(client):
    register(client, "Order User", "orderuser@test.com", "pass12345", "Employee")
    apply_for(client, "2026-09-07", "2026-09-07", "Submitted first")
    apply_for(client, "2026-08-03", "2026-08-03", "Submitted second")

    page = client.get("/").data
    assert page.index(b"2026-08-03") < page.index(b"2026-09-07")


def test_employee_can_cancel_pending_request(client):
    register(client, "Cancel User", "canceluser@test.com", "pass12345", "Employee")
    apply_for(client, "2026-08-03", "2026-08-04", "To cancel")
    with client.application.app_context():
        request_id = LeaveRequest.query.filter_by(reason="To cancel").first().id

    response = client.post(f"/requests/{request_id}/cancel")
    assert response.status_code == 302
    with client.application.app_context():
        cancelled = db.session.get(LeaveRequest, request_id)
        assert cancelled.status == "Cancelled"
        assert cancelled.user.leave_balance == 24
    assert b"Cancelled" in client.get("/").data


def test_cancelled_request_cannot_be_approved(client):
    request_id = submit_request_for_manager(client)
    client.get("/logout")
    login(client, "twiceemp@test.com", "pass12345")
    client.post(f"/requests/{request_id}/cancel")
    client.get("/logout")

    login(client, "twicemgr@test.com", "pass12345")
    response = client.post(f"/manage/{request_id}/approve", data={"comment": "ok"})
    assert response.status_code == 400
    with client.application.app_context():
        assert db.session.get(LeaveRequest, request_id).status == "Cancelled"
        assert User.query.filter_by(email="twiceemp@test.com").first().leave_balance == 24


def test_cannot_cancel_approved_request(client):
    request_id = submit_request_for_manager(client)
    client.post(f"/manage/{request_id}/approve", data={"comment": "ok"})
    client.get("/logout")

    login(client, "twiceemp@test.com", "pass12345")
    response = client.post(f"/requests/{request_id}/cancel")
    assert response.status_code == 400
    with client.application.app_context():
        assert db.session.get(LeaveRequest, request_id).status == "Approved"


def test_cannot_cancel_someone_elses_request(client):
    register(client, "Owner User", "owneruser@test.com", "pass12345", "Employee")
    apply_for(client, "2026-08-03", "2026-08-03", "Not yours")
    with client.application.app_context():
        request_id = LeaveRequest.query.filter_by(reason="Not yours").first().id
    client.get("/logout")

    register(client, "Other User", "otheruser@test.com", "pass12345", "Employee")
    response = client.post(f"/requests/{request_id}/cancel")
    assert response.status_code == 403
    with client.application.app_context():
        assert db.session.get(LeaveRequest, request_id).status == "Pending"


def test_manager_apply_returns_to_apply_page(client):
    register(client, "Boss", "boss@test.com", "pass12345", "Manager")
    with client.application.app_context():
        boss_id = User.query.filter_by(email="boss@test.com").first().id
    register(client, "Report", "report@test.com", "pass12345", "Employee", manager_id=boss_id)
    client.get("/logout")
    login(client, "boss@test.com", "pass12345")

    response = apply_for(client, "2026-08-03", "2026-08-03", "Manager leave")
    assert response.status_code == 302
    assert response.location == "/apply"
    assert b"2026-08-03" in client.get("/apply").data


def test_pages_use_the_timeoff_name(client):
    response = client.get("/login")
    assert b"Timeoff" in response.data
    assert b"Leavepoint" not in response.data

    register(client, "Brand User", "branduser@test.com", "pass12345", "Employee")
    login(client, "branduser@test.com", "pass12345")
    response = client.get("/")
    assert b"Timeoff" in response.data
    assert b"Leavepoint" not in response.data


def test_invite_email_uses_the_timeoff_name(client, monkeypatch):
    sent = []
    monkeypatch.setattr("app.send_email", lambda to_email, subject, body, **kwargs: sent.append((subject, body)) or True)

    register(client, "Brand Admin", "brandadmin@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import OrgRole
        admin = User.query.filter_by(email="brandadmin@test.com").first()
        admin.role = "Admin"
        role = OrgRole(organization_id=admin.organization_id, title="Brand Role", level=1)
        db.session.add(role)
        db.session.commit()
        role_id = role.id
    login(client, "brandadmin@test.com", "pass12345")

    client.post("/invite", data={"name": "New Person", "email": "newperson@test.com", "org_role_id": role_id})

    assert len(sent) == 1
    subject, body = sent[0]
    assert "Timeoff" in subject and "Timeoff" in body
    assert "Leavepoint" not in subject + body


# ---------- Emails ignore capital letters (checklist item 17) ----------

def make_admin(client, name, email):
    register(client, name, email, "pass12345", "Employee")
    with client.application.app_context():
        from app import OrgRole
        admin = User.query.filter_by(email=email).first()
        admin.role = "Admin"
        role = OrgRole(organization_id=admin.organization_id, title="Case Role", level=1)
        db.session.add(role)
        db.session.commit()
        return role.id


def test_login_works_with_capital_letters_and_spaces_in_email(client):
    register(client, "Case Login", "caselogin@test.com", "pass12345", "Employee")
    client.get("/logout")

    response = login(client, "  CaseLogin@Test.COM ", "pass12345")
    assert response.status_code == 302


def test_invite_stores_email_in_lowercase(client):
    role_id = make_admin(client, "Case Admin", "caseadmin@test.com")
    login(client, "caseadmin@test.com", "pass12345")

    response = client.post("/invite", data={
        "name": "Mixed Case Hire",
        "email": " Mixed.Case@Test.com ",
        "org_role_id": role_id
    })
    assert response.status_code == 200

    with client.application.app_context():
        from app import Invite
        assert Invite.query.filter_by(email="mixed.case@test.com").first() is not None


def test_invite_rejects_existing_email_with_different_capitals(client):
    role_id = make_admin(client, "Dup Admin", "dupadmin@test.com")
    register(client, "Existing Person", "existing@test.com", "pass12345", "Employee")
    login(client, "dupadmin@test.com", "pass12345")

    response = client.post("/invite", data={
        "name": "Same Person Again",
        "email": "EXISTING@test.com",
        "org_role_id": role_id
    })
    assert response.status_code == 400
    assert b"already exists" in response.data


def test_registering_from_mixed_case_invite_saves_lowercase_email(client):
    register(client, "Old Invite", "Old.Invite@Test.com", "pass12345", "Employee")
    with client.application.app_context():
        assert User.query.filter_by(email="old.invite@test.com").first() is not None


def test_admin_update_saves_email_in_lowercase_and_spots_duplicates(client):
    role_id = make_admin(client, "Upd Admin", "updcase@test.com")
    register(client, "Upd Target", "updtarget@test.com", "pass12345", "Employee")
    register(client, "Upd Other", "updother@test.com", "pass12345", "Employee")
    with client.application.app_context():
        target_id = User.query.filter_by(email="updtarget@test.com").first().id
    login(client, "updcase@test.com", "pass12345")

    clash = client.post(f"/users/{target_id}/update", data={"email": "UpdOther@Test.com", "org_role_id": role_id})
    assert clash.status_code == 400

    client.post(f"/users/{target_id}/update", data={"email": "New.Address@Test.com", "org_role_id": role_id})
    with client.application.app_context():
        assert db.session.get(User, target_id).email == "new.address@test.com"


def test_super_admin_created_org_admin_is_saved_in_lowercase(client):
    register(client, "Case Super", "casesuper@test.com", "pass12345", "Employee")
    with client.application.app_context():
        from app import Organization
        sup = User.query.filter_by(email="casesuper@test.com").first()
        sup.is_super_admin = True
        sup.organization_id = None
        org = Organization(name="Case Org")
        db.session.add(org)
        db.session.commit()
        org_id = org.id
    login(client, "casesuper@test.com", "pass12345")

    client.post("/super-admin/admins/new", data={
        "organization_id": org_id,
        "name": "Case Org Admin",
        "email": "Case.OrgAdmin@Test.com",
        "password": "pass12345",
        "confirm_password": "pass12345"
    })
    with client.application.app_context():
        assert User.query.filter_by(email="case.orgadmin@test.com").first() is not None


def test_forgot_password_works_with_capital_letters_in_email(client):
    register(client, "Case Forgot", "caseforgot@test.com", "pass12345", "Employee")
    client.get("/logout")

    client.post("/forgot-password", data={"email": "CaseForgot@TEST.com"})
    with client.application.app_context():
        from app import PasswordReset
        reset = PasswordReset.query.join(User).filter(User.email == "caseforgot@test.com").first()
        assert reset is not None

# ---------- Organization branding ----------

import io

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 100


def make_super_admin(client, email="brandsuper@test.com"):
    register(client, "Brand Super", email, "pass12345", "Employee")
    with client.application.app_context():
        user = User.query.filter_by(email=email).first()
        user.is_super_admin = True
        user.organization_id = None
        db.session.commit()
    login(client, email, "pass12345")


def create_org_form(**overrides):
    data = {"name": "Brand Org", "short_name": "brandorg"}
    data.update(overrides)
    return data


def get_org(client, name):
    with client.application.app_context():
        from app import Organization
        org = Organization.query.filter_by(name=name).first()
        if org is not None:
            db.session.expunge(org)
        return org


def test_create_organization_saves_branding(client):
    make_super_admin(client)
    response = client.post("/super-admin/organizations/new", data=create_org_form(
        short_name="  Acme-HQ ",
        display_name="Acme Corporation",
        brand_colour="#1a5e3a",
        logo=(io.BytesIO(PNG_BYTES), "logo.png"),
    ), content_type="multipart/form-data")
    assert response.status_code == 302

    with client.application.app_context():
        from app import Organization
        org = Organization.query.filter_by(name="Brand Org").first()
        assert org.short_name == "acme-hq"
        assert org.display_name == "Acme Corporation"
        assert org.brand_colour == "#1A5E3A"
        assert org.logo == PNG_BYTES
        assert org.logo_mimetype == "image/png"


@pytest.mark.parametrize("short_name, message", [
    ("", b"short name"),
    ("Has Spaces", b"lowercase letters"),
    ("-acme", b"lowercase letters"),
    ("www", b"reserved"),
])
def test_create_organization_rejects_bad_short_name_on_the_form(client, short_name, message):
    make_super_admin(client)
    response = client.post("/super-admin/organizations/new", data=create_org_form(short_name=short_name))
    assert response.status_code == 400
    assert message in response.data
    # Stays on the same form with what was typed still filled in
    assert b"Create organization" in response.data
    assert b'value="Brand Org"' in response.data
    assert get_org(client, "Brand Org") is None


def test_short_name_must_be_unique(client):
    make_super_admin(client)
    client.post("/super-admin/organizations/new", data=create_org_form(name="First", short_name="acme"))
    response = client.post("/super-admin/organizations/new", data=create_org_form(name="Second", short_name="ACME"))
    assert response.status_code == 400
    assert b"already used" in response.data
    assert get_org(client, "Second") is None


def test_duplicate_organization_name_shows_on_the_form(client):
    make_super_admin(client)
    client.post("/super-admin/organizations/new", data=create_org_form(name="Same Name", short_name="one"))
    response = client.post("/super-admin/organizations/new", data=create_org_form(name="Same Name", short_name="two"))
    assert response.status_code == 400
    assert b"already exists" in response.data
    assert b"Create organization" in response.data


def test_too_light_brand_colour_rejected(client):
    make_super_admin(client)
    response = client.post("/super-admin/organizations/new", data=create_org_form(brand_colour="#FFFF66"))
    assert response.status_code == 400
    assert b"too light" in response.data
    assert get_org(client, "Brand Org") is None


@pytest.mark.parametrize("filename, content, message", [
    ("logo.svg", b"<svg onload='alert(1)'></svg>", b"PNG, JPG or WebP"),
    ("logo.png", b"not really an image", b"PNG, JPG or WebP"),
    ("big.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * (200 * 1024), b"200 KB"),
], ids=["svg", "not-an-image", "too-big"])
def test_bad_logo_rejected(client, filename, content, message):
    make_super_admin(client)
    response = client.post("/super-admin/organizations/new", data=create_org_form(
        logo=(io.BytesIO(content), filename)
    ), content_type="multipart/form-data")
    assert response.status_code == 400
    assert message in response.data
    assert get_org(client, "Brand Org") is None


def test_edit_organization_keeps_replaces_and_removes_logo(client):
    make_super_admin(client)
    client.post("/super-admin/organizations/new", data=create_org_form(
        logo=(io.BytesIO(PNG_BYTES), "logo.png")
    ), content_type="multipart/form-data")
    org_id = get_org(client, "Brand Org").id
    edit_url = f"/super-admin/organizations/{org_id}/edit"

    # No new file: the logo stays
    client.post(edit_url, data=create_org_form(display_name="Renamed"))
    org = get_org(client, "Brand Org")
    assert org.display_name == "Renamed"
    assert org.logo_mimetype == "image/png"

    # New file: the logo is replaced
    client.post(edit_url, data=create_org_form(logo=(io.BytesIO(JPEG_BYTES), "logo.jpg")),
                content_type="multipart/form-data")
    assert get_org(client, "Brand Org").logo_mimetype == "image/jpeg"

    # Remove ticked: the logo goes
    client.post(edit_url, data=create_org_form(remove_logo="yes"))
    assert get_org(client, "Brand Org").logo_mimetype is None


def test_edit_organization_error_shows_on_the_form(client):
    make_super_admin(client)
    client.post("/super-admin/organizations/new", data=create_org_form(name="Taken", short_name="taken"))
    client.post("/super-admin/organizations/new", data=create_org_form(name="Mine", short_name="mine"))
    org_id = get_org(client, "Mine").id

    response = client.post(f"/super-admin/organizations/{org_id}/edit",
                           data=create_org_form(name="Mine", short_name="taken", industry="Retail"))
    assert response.status_code == 400
    assert b"already used" in response.data
    assert b'value="Retail"' in response.data
    assert get_org(client, "Mine").short_name == "mine"


def brand_member_org(client):
    """Register an employee and give their organization full branding."""
    register(client, "Brand Member", "brandmember@test.com", "pass12345", "Employee")
    with client.application.app_context():
        user = User.query.filter_by(email="brandmember@test.com").first()
        org = user.organization
        org.short_name = "acme"
        org.display_name = "Acme Corporation"
        org.brand_colour = "#1A5E3A"
        org.logo = PNG_BYTES
        org.logo_mimetype = "image/png"
        org.contact_email = "hr@acme.example"
        db.session.commit()
        return org.id


def test_organization_people_see_their_branding(client):
    org_id = brand_member_org(client)
    login(client, "brandmember@test.com", "pass12345")

    page = client.get("/").data
    assert b"Acme Corporation" in page
    assert b"--accent: #1A5E3A" in page
    assert f"/org-logo/{org_id}".encode() in page
    assert b"<title>My leave \xe2\x80\x94 Acme Corporation</title>" in page
    assert b"hr@acme.example" in page
    assert b"Timeoff by" in page and b"https://itsanira.in" in page


def test_super_admin_and_visitors_see_plain_timeoff(client):
    brand_member_org(client)
    client.get("/logout")
    page = client.get("/login").data
    assert b"--accent:" not in page
    assert b"Acme Corporation" not in page
    assert b"Timeoff by" in page

    make_super_admin(client)
    page = client.get("/super-admin").data
    assert b"--accent:" not in page
    assert b"Timeoff" in page


def test_org_logo_is_served_safely(client):
    org_id = brand_member_org(client)
    response = client.get(f"/org-logo/{org_id}")
    assert response.status_code == 200
    assert response.data == PNG_BYTES
    assert response.mimetype == "image/png"
    assert response.headers["X-Content-Type-Options"] == "nosniff"

    # Unchanged logo: the browser can reuse its copy
    again = client.get(f"/org-logo/{org_id}", headers={"If-None-Match": response.headers["ETag"]})
    assert again.status_code == 304


def test_org_logo_hidden_for_switched_off_or_missing(client):
    org_id = brand_member_org(client)
    with client.application.app_context():
        from app import Organization
        db.session.get(Organization, org_id).is_active = False
        db.session.commit()
    assert client.get(f"/org-logo/{org_id}").status_code == 404
    assert client.get("/org-logo/9999").status_code == 404


def test_invite_email_comes_from_the_organization(client, monkeypatch):
    sent = []
    monkeypatch.setattr("app.send_email",
                        lambda to_email, subject, body, from_name="Timeoff": sent.append((subject, body, from_name)) or True)
    brand_member_org(client)
    with client.application.app_context():
        from app import OrgRole
        admin = User.query.filter_by(email="brandmember@test.com").first()
        admin.role = "Admin"
        role = OrgRole(organization_id=admin.organization_id, title="Inv Role", level=1)
        db.session.add(role)
        db.session.commit()
        role_id = role.id
    login(client, "brandmember@test.com", "pass12345")

    client.post("/invite", data={"name": "Newbie", "email": "newbie@test.com", "org_role_id": role_id})
    subject, body, from_name = sent[0]
    assert "Acme Corporation" in subject and "Acme Corporation" in body
    assert from_name == "Acme Corporation"


def test_send_email_sender_name_cannot_break_the_header(monkeypatch):
    captured = {}

    class FakeSMTP:
        def __init__(self, *args): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def starttls(self): pass
        def login(self, *args): pass
        def send_message(self, msg): captured["from"] = msg["From"]

    monkeypatch.setenv("SMTP_EMAIL", "sender@example.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "x")
    monkeypatch.setattr("app.smtplib.SMTP", FakeSMTP)
    from app import send_email
    send_email("a@example.com", "Hi", "Body", from_name='Evil\r\nBcc: x@y.com <"')
    assert "\n" not in captured["from"] and "Bcc:" in captured["from"]
    assert captured["from"].endswith("<sender@example.com>")
