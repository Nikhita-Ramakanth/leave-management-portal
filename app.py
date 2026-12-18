import os
import re
import hashlib
import secrets
import smtplib
from email.mime.text import MIMEText
from flask import Flask, render_template, request, redirect, flash, Response
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFProtect, CSRFError
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import LoginManager, login_user, logout_user, UserMixin, login_required, current_user
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix

db = SQLAlchemy()
csrf = CSRFProtect()
# Counts requests per visitor IP address (the real one, thanks to ProxyFix)
limiter = Limiter(key_func=get_remote_address, storage_uri="memory://")

ROLES = ["Employee", "Manager", "Senior Manager", "Head of Practice", "Admin"]
PUBLIC_ROLES = ["Employee", "Manager", "Senior Manager", "Head of Practice"]
PRACTICES = ["Human Resources", "Finance", "Development", "Testing"]


def can_log_in(user):
    """A user can use the app only if their account and their organization are both active."""
    if not user.is_active:
        return False
    if user.organization is not None and not user.organization.is_active:
        return False
    return True


def get_user_in_my_org(user_id):
    """Return the user only if they belong to the logged-in admin's organization."""
    user = db.session.get(User, int(user_id))
    if user is None or user.organization_id != current_user.organization_id:
        return None
    return user


def normalize_email(email):
    # Emails are stored and compared in lowercase, without spaces around them,
    # so "Priya@Acme.com" and "priya@acme.com " are treated as the same address.
    return (email or "").strip().lower()


# ---------- Organization branding ----------

# Short names that can't be used for an organization's address, because the
# app or the company website needs them.
RESERVED_SHORT_NAMES = {
    "www", "timeoff", "admin", "api", "app", "mail", "email", "smtp", "staging",
    "sandbox", "test", "dev", "support", "help", "static", "status", "login"
}
SHORT_NAME_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,28}[a-z0-9])?$")
COLOUR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")
MAX_LOGO_BYTES = 200 * 1024
DEFAULT_ACCENT = "#4F46E5"


def detect_logo_type(data):
    """Return the image type for PNG, JPEG or WebP files, or None for anything else.
    The file's own bytes are checked, not its name. SVG is not allowed because it can carry scripts."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _channels(hex_colour):
    return [int(hex_colour[i:i + 2], 16) for i in (1, 3, 5)]


def contrast_with_white(hex_colour):
    """WCAG contrast ratio between the colour and white (1 = invisible, 21 = black)."""
    def linear(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (linear(c) for c in _channels(hex_colour))
    luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return 1.05 / (luminance + 0.05)


def mix_colour(hex_colour, target, amount):
    """Blend the colour towards target (0-255) by amount (0-1)."""
    mixed = [round(c + (target - c) * amount) for c in _channels(hex_colour)]
    return "#" + "".join(f"{c:02X}" for c in mixed)


def read_branding_form(form, files, org=None):
    """Check the branding fields of the create/edit organization forms.
    Returns (values, error). error is a message to show on the form, or None."""
    short_name = (form.get("short_name") or "").strip().lower()
    if not short_name:
        return None, "Please enter a short name for the organization's address."
    if not SHORT_NAME_PATTERN.match(short_name):
        return None, "The short name can only use lowercase letters, numbers and hyphens (up to 30), and can't start or end with a hyphen."
    if short_name in RESERVED_SHORT_NAMES:
        return None, f"The short name \"{short_name}\" is reserved. Please choose another."
    taken = Organization.query.filter(Organization.short_name == short_name)
    if org is not None:
        taken = taken.filter(Organization.id != org.id)
    if taken.first():
        return None, f"The short name \"{short_name}\" is already used by another organization."

    colour = (form.get("brand_colour") or "").strip()
    if colour:
        if not COLOUR_PATTERN.match(colour):
            return None, "The brand colour must look like #2A4FCC."
        colour = colour.upper()
        if contrast_with_white(colour) < 3:
            return None, "That brand colour is too light for white button text. Please pick a darker shade."
    else:
        colour = None

    values = {
        "short_name": short_name,
        "display_name": (form.get("display_name") or "").strip() or None,
        "brand_colour": colour,
        "remove_logo": form.get("remove_logo") == "yes",
        "logo": None,
        "logo_mimetype": None,
    }

    upload = files.get("logo") if files else None
    if upload is not None and upload.filename:
        data = upload.read(MAX_LOGO_BYTES + 1)
        if len(data) > MAX_LOGO_BYTES:
            return None, "The logo must be 200 KB or smaller."
        mimetype = detect_logo_type(data)
        if mimetype is None:
            return None, "The logo must be a PNG, JPG or WebP image."
        values["logo"] = data
        values["logo_mimetype"] = mimetype
    return values, None


def sender_name_for(user):
    """Emails to and about an organization's people come from the organization's name."""
    return user.organization.brand_name if user.organization else "Timeoff"


def apply_branding(org, values):
    org.short_name = values["short_name"]
    org.display_name = values["display_name"]
    org.brand_colour = values["brand_colour"]
    if values["logo"] is not None:
        org.logo = values["logo"]
        org.logo_mimetype = values["logo_mimetype"]
    elif values["remove_logo"]:
        org.logo = None
        org.logo_mimetype = None


def error_response(message, status_code=400):
    titles = {400: "Invalid request", 403: "Access denied", 404: "Not found", 429: "Too many attempts"}
    title = titles.get(status_code, "Something went wrong")
    return render_template("error.html", title=title, message=message), status_code

def send_email(to_email, subject, body, from_name="Timeoff"):
    smtp_email = os.environ.get("SMTP_EMAIL")
    smtp_password = os.environ.get("SMTP_APP_PASSWORD")
    if not smtp_email or not smtp_password:
        print(f"SMTP not configured - skipping email to {to_email}")
        return False
    msg = MIMEText(body)
    msg["Subject"] = subject
    # Show the organization's name as the sender; keep it to one safe line
    safe_name = re.sub(r"[\r\n<>\"]", "", from_name or "Timeoff").strip() or "Timeoff"
    msg["From"] = f"{safe_name} <{smtp_email}>"
    msg["To"] = to_email
    try:
        with smtplib.SMTP("smtp.gmail.com", 587) as server:
            server.starttls()
            server.login(smtp_email, smtp_password)
            server.send_message(msg)
        return True
    except Exception as e:
        print(f"Failed to send email to {to_email}: {e}")
        return False

class Organization(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    industry = db.Column(db.String(100), nullable=True)
    contact_email = db.Column(db.String(120), nullable=True)
    contact_phone = db.Column(db.String(20), nullable=True)
    address = db.Column(db.String(255), nullable=True)
    website = db.Column(db.String(255), nullable=True)
    employee_count = db.Column(db.Integer, nullable=True)
    subscription_type = db.Column(db.String(20), nullable=True)
    subscription_status = db.Column(db.String(20), nullable=True)
    subscription_start_date = db.Column(db.Date, nullable=True)
    # Branding: what the organization's own people see
    short_name = db.Column(db.String(30), unique=True, nullable=True)
    display_name = db.Column(db.String(150), nullable=True)
    brand_colour = db.Column(db.String(7), nullable=True)
    logo = db.deferred(db.Column(db.LargeBinary, nullable=True))
    logo_mimetype = db.Column(db.String(20), nullable=True)

    @property
    def brand_name(self):
        return self.display_name or self.name

    @property
    def has_logo(self):
        return self.logo_mimetype is not None

    @property
    def accent_colours(self):
        """The brand colour plus a darker hover shade and a pale background tint."""
        base = self.brand_colour or DEFAULT_ACCENT
        return {"accent": base, "hover": mix_colour(base, 0, 0.15), "soft": mix_colour(base, 255, 0.92)}

class OrgRole(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey("organization.id"), nullable=False)
    organization = db.relationship("Organization", backref="org_roles")
    title = db.Column(db.String(50), nullable=False)
    level = db.Column(db.Integer, nullable=False)


class OrgPractice(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey("organization.id"), nullable=False)
    organization = db.relationship("Organization", backref="org_practices")
    name = db.Column(db.String(50), nullable=False)
class Invite(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False)
    organization_id = db.Column(db.Integer, db.ForeignKey("organization.id"), nullable=False)
    organization = db.relationship("Organization", backref="invites")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    used = db.Column(db.Boolean, nullable=False, default=False)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), nullable=False)
    org_role_id = db.Column(db.Integer, db.ForeignKey("org_role.id"), nullable=False)
    org_role = db.relationship("OrgRole")
    org_practice_id = db.Column(db.Integer, db.ForeignKey("org_practice.id"), nullable=True)
    org_practice = db.relationship("OrgPractice")
    manager_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    manager = db.relationship("User", foreign_keys=[manager_id])

class PasswordReset(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    user = db.relationship("User")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    used = db.Column(db.Boolean, nullable=False, default=False)

class Holiday(db.Model):
    __table_args__ = (
        db.UniqueConstraint("organization_id", "date", name="uq_holiday_org_date"),
    )
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.String(20), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    organization_id = db.Column(db.Integer, db.ForeignKey("organization.id"), nullable=False)
    organization = db.relationship("Organization", backref="holidays")


def calculate_business_days(start_date_str, end_date_str, organization_id):
    start = datetime.strptime(start_date_str, "%Y-%m-%d")
    end = datetime.strptime(end_date_str, "%Y-%m-%d")
    holiday_dates = {h.date for h in Holiday.query.filter_by(organization_id=organization_id).all()}
    business_days = 0
    current = start
    while current <= end:
        current_str = current.strftime("%Y-%m-%d")
        if current.weekday() < 5 and current_str not in holiday_dates:
            business_days += 1
        current += timedelta(days=1)
    return business_days


class LeaveRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    user = db.relationship("User", foreign_keys=[user_id], backref="leave_requests")
    leave_type = db.Column(db.String(50), nullable=False)
    start_date = db.Column(db.String(20), nullable=False)
    end_date = db.Column(db.String(20), nullable=False)
    reason = db.Column(db.String(300))
    status = db.Column(db.String(20), default="Pending")
    manager_comment = db.Column(db.String(300))
    submitted_at = db.Column(db.DateTime, default=datetime.utcnow)


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(30), nullable=False, default="Employee")
    org_practice_id = db.Column(db.Integer, db.ForeignKey("org_practice.id"), nullable=True)
    org_practice = db.relationship("OrgPractice", backref="users")
    leave_balance = db.Column(db.Integer, nullable=False, default=24)
    phone_number = db.Column(db.String(20), nullable=True)
    manager_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    manager = db.relationship("User", remote_side=[id], backref="team_members")
    is_super_admin = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    organization_id = db.Column(db.Integer, db.ForeignKey("organization.id"), nullable=True)
    organization = db.relationship("Organization", backref="users")
    org_role_id = db.Column(db.Integer, db.ForeignKey("org_role.id"), nullable=True)
    org_role = db.relationship("OrgRole", backref="users")
    # Replaces Flask-Login's built-in is_active (always True) with a real, stored flag
    is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())

def create_app(test_config=None):
    app = Flask(__name__)

    if test_config:
        app.config.update(test_config)
    else:
        app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
            "DATABASE_URL", "sqlite:///leave.db"
        )

    db.init_app(app)
    Migrate(app, db)

    secret_key = os.environ.get("SECRET_KEY")
    if not secret_key:
        # Never fall back to a fixed, guessable key. A random key is safe but changes on
        # every restart, which logs everyone out, so production must set SECRET_KEY.
        print("WARNING: SECRET_KEY is not set - using a temporary random key. Everyone is logged out on restart.")
        secret_key = secrets.token_hex(32)
    app.config["SECRET_KEY"] = secret_key

    # Cookies: only sent over HTTPS, hidden from JavaScript, and not sent on cross-site requests
    app.config["SESSION_COOKIE_SECURE"] = True
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["REMEMBER_COOKIE_SECURE"] = True
    app.config["REMEMBER_COOKIE_HTTPONLY"] = True
    app.config["REMEMBER_COOKIE_SAMESITE"] = "Lax"

    # Nginx sits in front of the app. Trust its X-Forwarded-For / X-Forwarded-Proto headers
    # so the app knows the visitor used https and builds https:// links in emails.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    # Every POST form must include the hidden csrf_token field
    csrf.init_app(app)

    limiter.init_app(app)

    @app.errorhandler(429)
    def handle_too_many_requests(e):
        message = "Too many attempts. Please wait a few minutes and try again."
        # Show the message on the same form, so people don't lose their place
        if request.path == "/login":
            return render_template("login.html", error=message, email=request.form.get("email", "")), 429
        if request.path == "/forgot-password":
            return render_template("forgot_password.html", submitted=False, error=message), 429
        return error_response(message, 429)

    @app.context_processor
    def inject_branding():
        # People in an organization see its name, logo and colour. The Super Admin and
        # visitors who aren't logged in see the plain Timeoff look.
        org = None
        if current_user.is_authenticated and not current_user.is_super_admin:
            org = current_user.organization
        return {"brand": org, "brand_name": org.brand_name if org else "Timeoff"}

    @app.route("/org-logo/<int:org_id>")
    def org_logo(org_id):
        org = db.session.get(Organization, org_id)
        if org is None or not org.is_active or not org.has_logo:
            return error_response("Not found", 404)
        response = Response(org.logo, mimetype=org.logo_mimetype)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-cache"
        response.set_etag(hashlib.sha256(org.logo).hexdigest())
        return response.make_conditional(request)

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        return error_response("This form has expired. Please go back, refresh the page and try again.", 400)

    login_manager = LoginManager()
    login_manager.init_app(app)
    login_manager.login_view = "login"

    @login_manager.user_loader
    def load_user(user_id):
        user = db.session.get(User, int(user_id))
        # A deactivated user (or org) is logged out on their very next click
        if user is None or not can_log_in(user):
            return None
        return user

    def home_url():
        # Managers still land on Manage Requests, so their own leave lives at /apply
        return "/apply" if current_user.team_members else "/"

    def render_home(error=None, form=None, status_code=200):
        """The employee home page: balance, the apply form and my requests, all on one screen."""
        my_requests = LeaveRequest.query.filter_by(
            user_id=current_user.id
        ).order_by(LeaveRequest.id.desc()).all()
        all_holidays = Holiday.query.filter_by(
            organization_id=current_user.organization_id
        ).order_by(Holiday.date).all()
        today = datetime.utcnow().strftime("%Y-%m-%d")
        return render_template(
            "index.html",
            my_requests=my_requests,
            upcoming_holidays=[h for h in all_holidays if h.date >= today][:5],
            holiday_dates=[h.date for h in all_holidays],
            error=error,
            form=form or {},
            calc_days=org_calc_days
        ), status_code

    @app.route("/")
    def home():
        if current_user.is_authenticated and current_user.is_super_admin:
            return redirect("/super-admin")
        if current_user.is_authenticated and current_user.team_members:
            return redirect("/manage")
        if not current_user.is_authenticated:
            # No separate launch page: logged-out visitors see the login form straight away
            return render_template("login.html")
        return render_home()

    @app.route("/apply", methods=["GET", "POST"])
    @login_required
    def apply():
        if request.method == "GET":
            return render_home()

        # Any problem is shown on the same page, with what they typed kept in the form
        start_date = request.form.get("start_date", "")
        end_date = request.form.get("end_date", "")
        if not start_date or not end_date:
            return render_home("Please pick a start and an end date.", request.form, 400)
        if end_date < start_date:
            return render_home("The end date can't be before the start date.", request.form, 400)
        days_requested = calculate_business_days(start_date, end_date, current_user.organization_id)
        if days_requested == 0:
            return render_home("Those dates are all weekends or holidays, so no leave is needed.", request.form, 400)
        if days_requested > current_user.leave_balance:
            return render_home(
                f"Not enough balance: this needs {days_requested} business days and you have {current_user.leave_balance} left.",
                request.form, 400
            )

        new_request = LeaveRequest(
            user_id=current_user.id,
            leave_type=request.form["leave_type"],
            start_date=start_date,
            end_date=end_date,
            reason=request.form.get("reason", "")
        )
        db.session.add(new_request)
        db.session.commit()

        if current_user.manager:
            send_email(
                to_email=current_user.manager.email,
                subject=f"New leave request from {current_user.name}",
                from_name=sender_name_for(current_user),
                body=f"{current_user.name} has submitted a {new_request.leave_type} leave request from {new_request.start_date} to {new_request.end_date}.\n\nReason: {new_request.reason}\n\nReview it at {request.host_url}manage"
            )
            flash(f"Request sent to {current_user.manager.name} for {days_requested} business day{'s' if days_requested != 1 else ''}.")
        else:
            flash(f"Request submitted for {days_requested} business day{'s' if days_requested != 1 else ''}.")

        # Back to the same page: the new request shows at the top of My requests
        return redirect(home_url())

    @app.route("/requests/<int:request_id>/cancel", methods=["POST"])
    @login_required
    def cancel_request(request_id):
        leave_request = LeaveRequest.query.get_or_404(request_id)
        if leave_request.user_id != current_user.id:
            return error_response("Access denied - you can only cancel your own requests", 403)
        if leave_request.status != "Pending":
            return error_response(f"This request has already been {leave_request.status.lower()}", 400)
        leave_request.status = "Cancelled"
        db.session.commit()

        if current_user.manager:
            send_email(
                to_email=current_user.manager.email,
                subject=f"{current_user.name} cancelled a leave request",
                from_name=sender_name_for(current_user),
                body=f"{current_user.name} cancelled their {leave_request.leave_type} leave request from {leave_request.start_date} to {leave_request.end_date}. No action is needed."
            )
        flash("Request cancelled.")
        return redirect(home_url())

    def org_calc_days(start_date_str, end_date_str):
        # Used by templates: counts days using the logged-in user's organization holidays
        return calculate_business_days(start_date_str, end_date_str, current_user.organization_id)

    @app.route("/requests")
    @login_required
    def view_requests():
        my_requests = LeaveRequest.query.filter_by(
            user_id=current_user.id
        ).order_by(LeaveRequest.id.desc()).all()
        team_requests = []
        if current_user.team_members:
            team_ids = [member.id for member in current_user.team_members]
            team_requests = LeaveRequest.query.filter(
                LeaveRequest.user_id.in_(team_ids)
            ).order_by(LeaveRequest.id.desc()).all()
        return render_template(
            "requests.html",
            my_requests=my_requests,
            team_requests=team_requests,
            calc_days=org_calc_days
        )

    @app.route("/register", methods=["GET", "POST"])
    @limiter.limit("10 per hour", methods=["POST"])
    def register():
        token = request.args.get("invite") or request.form.get("invite")
        invite = Invite.query.filter_by(token=token).first() if token else None

        if invite is None or invite.used or invite.expires_at < datetime.utcnow():
            return render_template("invite_invalid.html"), 400

        if request.method == "POST":
            error = None
            if request.form["password"] != request.form["confirm_password"]:
                error = "Passwords do not match."
            elif len(request.form["password"]) < 8:
                error = "Password must be at least 8 characters."
            elif User.query.filter_by(email=normalize_email(invite.email)).first():
                error = "An account with this email already exists. Try logging in instead."
            if error:
                return render_template("register.html", invite=invite, invite_token=token, error=error), 400

            hashed_password = generate_password_hash(request.form["password"])
            new_user = User(
                name=invite.name,
                email=normalize_email(invite.email),
                password_hash=hashed_password,
                role="Employee",
                org_role_id=invite.org_role_id,
                org_practice_id=invite.org_practice_id,
                manager_id=invite.manager_id,
                organization_id=invite.organization_id
            )
            db.session.add(new_user)
            invite.used = True
            db.session.commit()
            # They just chose their password, so log them in instead of asking for it again
            login_user(new_user)
            return redirect("/")

        return render_template("register.html", invite=invite, invite_token=token)

    @app.route("/login", methods=["GET", "POST"])
    @limiter.limit("10 per minute; 50 per hour", methods=["POST"])
    def login():
        if request.method == "GET" and current_user.is_authenticated:
            return redirect("/")
        if request.method == "POST":
            user = User.query.filter_by(email=normalize_email(request.form["email"])).first()
            if user and check_password_hash(user.password_hash, request.form["password"]):
                if not can_log_in(user):
                    return render_template(
                        "login.html",
                        error="This account has been deactivated. Please contact your administrator.",
                        email=request.form["email"]
                    ), 403
                login_user(user)
                if user.is_super_admin:
                    return redirect("/super-admin")
                return redirect("/")
            # Stay on the login page, keep the email filled in, and show the message above the form
            return render_template("login.html", error="Invalid email or password.", email=request.form["email"]), 401
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        logout_user()
        return redirect("/login")

    @app.route("/manage")
    @login_required
    def manage_requests():
        if not current_user.team_members:
            return error_response("Access denied - you have no team members to manage", 403)
        team_ids = [member.id for member in current_user.team_members]
        pending = LeaveRequest.query.filter(
            LeaveRequest.user_id.in_(team_ids),
            LeaveRequest.status == "Pending"
        ).all()
        return render_template("manage_requests.html", requests=pending, calc_days=org_calc_days)

    @app.route("/manage/<int:request_id>/approve", methods=["POST"])
    @login_required
    def approve_request(request_id):
        leave_request = LeaveRequest.query.get_or_404(request_id)
        if leave_request.user.manager_id != current_user.id:
            return error_response("Access denied - not your team member", 403)
        if leave_request.status != "Pending":
            return error_response(f"This request has already been {leave_request.status.lower()}", 400)
        days = calculate_business_days(
            leave_request.start_date, leave_request.end_date, leave_request.user.organization_id
        )
        leave_request.user.leave_balance -= days
        leave_request.status = "Approved"
        leave_request.manager_comment = request.form.get("comment", "")
        db.session.commit()

        send_email(
            to_email=leave_request.user.email,
            subject="Your leave request was approved",
            from_name=sender_name_for(leave_request.user),
            body=f"Your {leave_request.leave_type} leave request from {leave_request.start_date} to {leave_request.end_date} has been approved.\n\nComment: {leave_request.manager_comment}"
        )

        return redirect("/manage")

    @app.route("/manage/<int:request_id>/reject", methods=["POST"])
    @login_required
    def reject_request(request_id):
        leave_request = LeaveRequest.query.get_or_404(request_id)
        if leave_request.user.manager_id != current_user.id:
            return error_response("Access denied - not your team member", 403)
        if leave_request.status != "Pending":
            return error_response(f"This request has already been {leave_request.status.lower()}", 400)
        leave_request.status = "Rejected"
        leave_request.manager_comment = request.form.get("comment", "")
        db.session.commit()

        send_email(
            to_email=leave_request.user.email,
            subject="Your leave request was rejected",
            from_name=sender_name_for(leave_request.user),
            body=f"Your {leave_request.leave_type} leave request from {leave_request.start_date} to {leave_request.end_date} was rejected.\n\nComment: {leave_request.manager_comment}"
        )

        return redirect("/manage")

    @app.route("/holidays", methods=["GET", "POST"])
    @login_required
    def holidays():
        if current_user.role != "Admin":
            return error_response("Access denied - Admins only", 403)
        if request.method == "POST":
            already_exists = Holiday.query.filter_by(
                organization_id=current_user.organization_id,
                date=request.form["date"]
            ).first()
            if already_exists:
                return error_response("A holiday already exists on this date", 400)
            new_holiday = Holiday(
                date=request.form["date"],
                name=request.form["name"],
                organization_id=current_user.organization_id
            )
            db.session.add(new_holiday)
            db.session.commit()
        all_holidays = Holiday.query.filter_by(
            organization_id=current_user.organization_id
        ).order_by(Holiday.date).all()
        return render_template("holidays.html", holidays=all_holidays)
    @app.route("/users")
    @login_required
    def manage_users():
        if current_user.role != "Admin":
            return error_response("Access denied - Admins only", 403)
        all_users = User.query.filter(
            User.id != current_user.id,
            User.organization_id == current_user.organization_id
        ).all()
        org_roles = OrgRole.query.filter_by(organization_id=current_user.organization_id).order_by(OrgRole.level.desc()).all()
        org_practices = OrgPractice.query.filter_by(organization_id=current_user.organization_id).order_by(OrgPractice.name).all()
        return render_template("manage_users.html", users=all_users, org_roles=org_roles, org_practices=org_practices)

    @app.route("/users/<int:user_id>/reassign", methods=["POST"])
    @login_required
    def reassign_user(user_id):
        if current_user.role != "Admin":
            return error_response("Access denied - Admins only", 403)
        user_to_update = get_user_in_my_org(user_id)
        if user_to_update is None:
            return error_response("User not found", 404)

        new_manager_id = request.form.get("manager_id") or None

        if new_manager_id:
            new_manager = get_user_in_my_org(new_manager_id)
            if new_manager is None or not new_manager.is_active:
                return error_response("Invalid manager selection", 400)
            if new_manager.org_practice_id != user_to_update.org_practice_id:
                return error_response("Invalid selection: manager must belong to the same department", 400)
            if int(new_manager_id) == user_to_update.id:
                return error_response("A user cannot report to themselves", 400)

        user_to_update.manager_id = new_manager_id
        db.session.commit()
        return redirect("/users")

    @app.route("/users/<int:user_id>/promote-admin", methods=["POST"])
    @login_required
    def promote_admin(user_id):
        if current_user.role != "Admin":
            return error_response("Access denied - Admins only", 403)
        user_to_promote = get_user_in_my_org(user_id)
        if user_to_promote is None:
            return error_response("User not found", 404)
        user_to_promote.role = "Admin"
        db.session.commit()
        return redirect("/users")

    @app.route("/users/<int:user_id>/deactivate", methods=["POST"])
    @login_required
    def deactivate_user(user_id):
        if current_user.role != "Admin":
            return error_response("Access denied - Admins only", 403)
        user_to_change = get_user_in_my_org(user_id)
        if user_to_change is None:
            return error_response("User not found", 404)
        if user_to_change.id == current_user.id:
            return error_response("You cannot deactivate your own account", 400)
        if any(member.is_active for member in user_to_change.team_members):
            return error_response("This person still has team members. Reassign them to another manager first.", 400)
        user_to_change.is_active = False
        db.session.commit()
        return redirect("/users")

    @app.route("/users/<int:user_id>/reactivate", methods=["POST"])
    @login_required
    def reactivate_user(user_id):
        if current_user.role != "Admin":
            return error_response("Access denied - Admins only", 403)
        user_to_change = get_user_in_my_org(user_id)
        if user_to_change is None:
            return error_response("User not found", 404)
        user_to_change.is_active = True
        db.session.commit()
        return redirect("/users")

    @app.route("/users/<int:user_id>/update", methods=["POST"])
    @login_required
    def update_user(user_id):
        if current_user.role != "Admin":
            return error_response("Access denied - Admins only", 403)
        user_to_update = get_user_in_my_org(user_id)
        if user_to_update is None:
            return error_response("User not found", 404)

        new_email = normalize_email(request.form["email"])
        existing = User.query.filter(User.email == new_email, User.id != user_to_update.id).first()
        if existing:
            return error_response("An account with this email already exists", 400)

        org_role = db.session.get(OrgRole, int(request.form["org_role_id"]))
        if org_role is None or org_role.organization_id != current_user.organization_id:
            return error_response("Invalid role selection", 400)

        org_practice_id = request.form.get("org_practice_id") or None
        manager_id = request.form.get("manager_id") or None

        if manager_id:
            if int(manager_id) == user_to_update.id:
                return error_response("A user cannot report to themselves", 400)
            new_manager = get_user_in_my_org(manager_id)
            if new_manager is None or new_manager.role == "Admin" or not new_manager.is_active:
                return error_response("Invalid manager selection", 400)
            submitted_practice_id = int(org_practice_id) if org_practice_id else None
            if new_manager.org_practice_id != submitted_practice_id:
                return error_response("Invalid selection: manager must belong to the same department", 400)
            if new_manager.org_role is None or new_manager.org_role.level <= org_role.level:
                return error_response("Invalid selection: manager must be at a higher level", 400)

        user_to_update.email = new_email
        user_to_update.org_role_id = org_role.id
        user_to_update.org_practice_id = org_practice_id
        user_to_update.manager_id = manager_id
        db.session.commit()
        return redirect("/users")

    @app.route("/super-admin")
    @login_required
    def super_admin_dashboard():
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        organizations = Organization.query.order_by(Organization.created_at.desc()).all()
        total_orgs = len(organizations)
        total_users = User.query.filter(User.organization_id.isnot(None)).count()
        active_orgs = Organization.query.filter_by(is_active=True).count()
        return render_template(
            "super_admin_dashboard.html",
            organizations=organizations,
            total_orgs=total_orgs,
            total_users=total_users,
            active_orgs=active_orgs
        )

    @app.route("/super-admin/admins/new", methods=["GET", "POST"])
    @login_required
    def create_org_admin():
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        if request.method == "POST":
            if request.form["password"] != request.form["confirm_password"]:
                return error_response("Passwords do not match", 400)
            if len(request.form["password"]) < 8:
                return error_response("Password must be at least 8 characters", 400)
            if User.query.filter_by(email=normalize_email(request.form["email"])).first():
                return error_response("An account with this email already exists", 400)

            hashed_password = generate_password_hash(request.form["password"])
            new_admin = User(
                name=request.form["name"],
                email=normalize_email(request.form["email"]),
                password_hash=hashed_password,
                role="Admin",
                organization_id=int(request.form["organization_id"])
            )
            db.session.add(new_admin)
            db.session.commit()
            return redirect("/super-admin")
        organizations = Organization.query.filter_by(is_active=True).order_by(Organization.name).all()
        return render_template("create_org_admin.html", organizations=organizations)

    @app.route("/super-admin/organizations/<int:org_id>/toggle-active", methods=["POST"])
    @login_required
    def toggle_organization_active(org_id):
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        org = db.session.get(Organization, org_id)
        if org is None:
            return error_response("Organization not found", 404)
        org.is_active = not org.is_active
        db.session.commit()
        return redirect("/super-admin")

    @app.route("/super-admin/organizations/<int:org_id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_organization(org_id):
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        org = db.session.get(Organization, org_id)
        if org is None:
            return error_response("Organization not found", 404)
        if request.method == "POST":
            existing = Organization.query.filter(
                Organization.name == request.form["name"],
                Organization.id != org.id
            ).first()
            if existing:
                return render_template("edit_organization.html", org=org, form=request.form,
                                       error="An organization with this name already exists."), 400
            branding, error = read_branding_form(request.form, request.files, org)
            if error:
                return render_template("edit_organization.html", org=org, form=request.form, error=error), 400
            apply_branding(org, branding)
            org.name = request.form["name"]
            org.industry = request.form.get("industry") or None
            org.contact_email = request.form.get("contact_email") or None
            org.contact_phone = request.form.get("contact_phone") or None
            org.address = request.form.get("address") or None
            org.website = request.form.get("website") or None
            org.employee_count = int(request.form["employee_count"]) if request.form.get("employee_count") else None
            org.subscription_type = request.form.get("subscription_type") or None
            org.subscription_status = request.form.get("subscription_status") or None
            db.session.commit()
            return redirect("/super-admin")
        return render_template("edit_organization.html", org=org, form=None)

    @app.route("/super-admin/organizations/<int:org_id>/roles", methods=["GET", "POST"])
    @login_required
    def manage_org_roles(org_id):
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        org = db.session.get(Organization, org_id)
        if org is None:
            return error_response("Organization not found", 404)
        if request.method == "POST":
            new_role = OrgRole(
                organization_id=org_id,
                title=request.form["title"],
                level=int(request.form["level"])
            )
            db.session.add(new_role)
            db.session.commit()
            return redirect(f"/super-admin/organizations/{org_id}/roles")
        roles = OrgRole.query.filter_by(organization_id=org_id).order_by(OrgRole.level.desc()).all()
        return render_template("manage_org_roles.html", org=org, roles=roles)

    @app.route("/super-admin/organizations/<int:org_id>/roles/<int:role_id>/delete", methods=["POST"])
    @login_required
    def delete_org_role(org_id, role_id):
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        role = db.session.get(OrgRole, role_id)
        if role is None or role.organization_id != org_id:
            return error_response("Role not found", 404)
        db.session.delete(role)
        db.session.commit()
        return redirect(f"/super-admin/organizations/{org_id}/roles")

    @app.route("/super-admin/organizations/<int:org_id>/practices", methods=["GET", "POST"])
    @login_required
    def manage_org_practices(org_id):
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        org = db.session.get(Organization, org_id)
        if org is None:
            return error_response("Organization not found", 404)
        if request.method == "POST":
            new_practice = OrgPractice(
                organization_id=org_id,
                name=request.form["name"]
            )
            db.session.add(new_practice)
            db.session.commit()
            return redirect(f"/super-admin/organizations/{org_id}/practices")
        practices = OrgPractice.query.filter_by(organization_id=org_id).order_by(OrgPractice.name).all()
        return render_template("manage_org_practices.html", org=org, practices=practices)

    @app.route("/super-admin/organizations/<int:org_id>/practices/<int:practice_id>/delete", methods=["POST"])
    @login_required
    def delete_org_practice(org_id, practice_id):
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        practice = db.session.get(OrgPractice, practice_id)
        if practice is None or practice.organization_id != org_id:
            return error_response("Practice not found", 404)
        db.session.delete(practice)
        db.session.commit()
        return redirect(f"/super-admin/organizations/{org_id}/practices")

    @app.route("/invite", methods=["GET", "POST"])
    @login_required
    def create_invite():
        if current_user.role != "Admin":
            return error_response("Access denied - Admins only", 403)
        if request.method == "POST":
            org_role = db.session.get(OrgRole, int(request.form["org_role_id"]))
            if org_role is None or org_role.organization_id != current_user.organization_id:
                return error_response("Invalid role selection", 400)

            org_practice_id = request.form.get("org_practice_id") or None
            manager_id = request.form.get("manager_id") or None

            if manager_id:
                selected_manager = get_user_in_my_org(manager_id)
                if selected_manager is None or not selected_manager.is_active:
                    return error_response("Invalid manager selection", 400)
                manager_practice_id = selected_manager.org_practice_id
                submitted_practice_id = int(org_practice_id) if org_practice_id else None
                if manager_practice_id != submitted_practice_id:
                    return error_response("Invalid selection: manager must belong to the same department", 400)
                if selected_manager.org_role is None or selected_manager.org_role.level <= org_role.level:
                    return error_response("Invalid selection: manager must be at a higher level than the invited role", 400)

            if User.query.filter_by(email=normalize_email(request.form["email"])).first():
                return error_response("An account with this email already exists", 400)

            import secrets as secrets_module
            token = secrets_module.token_urlsafe(32)
            new_invite = Invite(
                token=token,
                organization_id=current_user.organization_id,
                expires_at=datetime.utcnow() + timedelta(days=7),
                name=request.form["name"],
                email=normalize_email(request.form["email"]),
                org_role_id=org_role.id,
                org_practice_id=org_practice_id,
                manager_id=manager_id
            )
            db.session.add(new_invite)
            db.session.commit()
            invite_link = f"{request.host_url}register?invite={token}"
            email_sent = send_email(
                to_email=normalize_email(request.form["email"]),
                subject=f"You're invited to {current_user.organization.brand_name} on Timeoff",
                from_name=sender_name_for(current_user),
                body=f"Hi {request.form['name']},\n\nYou've been invited to join {current_user.organization.brand_name} on Timeoff. Click the link below to complete your registration and set your password:\n\n{invite_link}\n\nThis link expires in 7 days."
            )
            return render_template("invite_created.html", invite_link=invite_link, email_sent=email_sent)

        org_roles = OrgRole.query.filter_by(organization_id=current_user.organization_id).order_by(OrgRole.level.desc()).all()
        org_practices = OrgPractice.query.filter_by(organization_id=current_user.organization_id).order_by(OrgPractice.name).all()
        lowest_level = min((r.level for r in org_roles), default=None)
        potential_managers = User.query.filter(
            User.organization_id == current_user.organization_id,
            User.role != "Admin",
            User.org_role_id.isnot(None),
            User.is_active.is_(True)
        ).all()
        potential_managers = [
            m for m in potential_managers
            if m.org_role and m.org_role.level != lowest_level
        ]
        return render_template(
            "create_invite.html",
            managers=potential_managers,
            org_roles=org_roles,
            org_practices=org_practices
        )
    @app.route("/forgot-password", methods=["GET", "POST"])
    @limiter.limit("5 per hour", methods=["POST"])
    def forgot_password():
        if request.method == "POST":
            user = User.query.filter_by(email=normalize_email(request.form["email"])).first()
            if user and can_log_in(user):
                import secrets as secrets_module
                token = secrets_module.token_urlsafe(32)
                reset = PasswordReset(
                    token=token,
                    user_id=user.id,
                    expires_at=datetime.utcnow() + timedelta(hours=1)
                )
                db.session.add(reset)
                db.session.commit()
                reset_link = f"{request.host_url}reset-password?token={token}"
                send_email(
                    to_email=user.email,
                    subject="Reset your Timeoff password",
                    from_name=sender_name_for(user),
                    body=f"Hi {user.name},\n\nClick the link below to reset your password. This link expires in 1 hour.\n\n{reset_link}\n\nIf you didn't request this, you can safely ignore this email."
                )
            return render_template("forgot_password.html", submitted=True)
        return render_template("forgot_password.html", submitted=False)

    @app.route("/reset-password", methods=["GET", "POST"])
    @limiter.limit("10 per hour", methods=["POST"])
    def reset_password():
        token = request.args.get("token") or request.form.get("token")
        reset = PasswordReset.query.filter_by(token=token).first() if token else None

        if reset is None or reset.used or reset.expires_at < datetime.utcnow():
            return render_template("invite_invalid.html"), 400

        if request.method == "POST":
            error = None
            if request.form["password"] != request.form["confirm_password"]:
                error = "Passwords do not match."
            elif len(request.form["password"]) < 8:
                error = "Password must be at least 8 characters."
            if error:
                return render_template("reset_password.html", token=token, error=error), 400

            reset.user.password_hash = generate_password_hash(request.form["password"])
            reset.used = True
            db.session.commit()
            # They just chose a new password, so log them in instead of asking for it again
            if can_log_in(reset.user):
                login_user(reset.user)
                if reset.user.is_super_admin:
                    return redirect("/super-admin")
                return redirect("/")
            return redirect("/login")

        return render_template("reset_password.html", token=token)

    
    @app.cli.command("create-admin")
    def create_admin():
        import getpass
        print("=== Create the first Admin account ===")
        name = input("Full name: ")
        email = normalize_email(input("Email: "))
        password = getpass.getpass("Password: ")

        existing = User.query.filter_by(email=email).first()
        if existing:
            print(f"A user with email {email} already exists.")
            return

        hashed_password = generate_password_hash(password)
        admin_user = User(
            name=name,
            email=email,
            password_hash=hashed_password,
            role="Admin"
        )
        db.session.add(admin_user)
        db.session.commit()
        print(f"Admin account created for {name} ({email}).")

    @app.cli.command("promote-super-admin")
    def promote_super_admin():
        email = normalize_email(input("Email of the account to promote to Super Admin: "))
        user = User.query.filter_by(email=email).first()
        if user is None:
            print(f"No user found with email {email}.")
            return
        user.is_super_admin = True
        user.organization_id = None
        db.session.commit()
        print(f"{user.name} ({user.email}) promoted to Super Admin.")

    @app.route("/super-admin/organizations/new", methods=["GET", "POST"])
    @login_required
    def create_organization():
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        if request.method == "POST":
            if Organization.query.filter_by(name=request.form["name"]).first():
                return render_template("create_organization.html", form=request.form,
                                       error="An organization with this name already exists."), 400
            branding, error = read_branding_form(request.form, request.files)
            if error:
                return render_template("create_organization.html", form=request.form, error=error), 400
            new_org = Organization(
                name=request.form["name"],
                industry=request.form.get("industry") or None,
                contact_email=request.form.get("contact_email") or None,
                contact_phone=request.form.get("contact_phone") or None,
                address=request.form.get("address") or None,
                website=request.form.get("website") or None,
                employee_count=int(request.form["employee_count"]) if request.form.get("employee_count") else None,
                subscription_type=request.form.get("subscription_type") or None,
                subscription_status=request.form.get("subscription_status") or None
            )
            apply_branding(new_org, branding)
            db.session.add(new_org)
            db.session.commit()
            return redirect(f"/super-admin/organizations/{new_org.id}/setup")
        return render_template("create_organization.html", form={})

    @app.route("/super-admin/organizations/<int:org_id>/setup")
    @login_required
    def org_setup(org_id):
        if not current_user.is_super_admin:
            return error_response("Access denied - Super Admins only", 403)
        org = db.session.get(Organization, org_id)
        if org is None:
            return error_response("Organization not found", 404)
        return render_template("org_setup.html", org=org)

    return app


if __name__ == "__main__":
    app = create_app()
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    app.run(debug=debug_mode, host="0.0.0.0", port=5000)
