from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import ROLES, User
from ..security import current_user, hash_password, require_admin, verify_password
from ..web import flash, render

router = APIRouter()


@router.get("/users")
def users_page(request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    users = db.query(User).order_by(User.role, User.username).all()
    return render(request, "users.html", users=users)


@router.post("/users")
def create_user(request: Request, username: str = Form(...), password: str = Form(...), full_name: str = Form(""),
                role: str = Form("manager"), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    username = username.strip()
    if role not in ROLES:
        raise HTTPException(400)
    if not username or len(password) < 6:
        flash(request, "Логин обязателен, пароль — минимум 6 символов", "error")
    elif db.query(User).filter(User.username == username).first():
        flash(request, f"Пользователь «{username}» уже существует", "error")
    else:
        db.add(User(username=username, full_name=full_name.strip(), role=role,
                    password_hash=hash_password(password)))
        db.commit()
        flash(request, f"Пользователь «{username}» создан")
    return RedirectResponse("/users", status_code=303)


@router.post("/users/{user_id}")
def update_user(user_id: int, request: Request, full_name: str = Form(""), role: str = Form("manager"),
                is_active: str = Form(""), password: str = Form(""), admin: User = Depends(require_admin),
                db: Session = Depends(get_db)):
    u = db.get(User, user_id)
    if not u or role not in ROLES:
        raise HTTPException(404)
    if u.id == admin.id and (role != "admin" or not is_active):
        flash(request, "Нельзя снять с себя права администратора или заблокировать себя", "error")
        return RedirectResponse("/users", status_code=303)
    u.full_name = full_name.strip()
    u.role = role
    u.is_active = bool(is_active)
    if password:
        if len(password) < 6:
            flash(request, "Пароль — минимум 6 символов", "error")
            return RedirectResponse("/users", status_code=303)
        u.password_hash = hash_password(password)
    db.commit()
    flash(request, f"Пользователь «{u.username}» обновлён")
    return RedirectResponse("/users", status_code=303)


@router.get("/profile")
def profile(request: Request, user: User = Depends(current_user)):
    return render(request, "profile.html")


@router.post("/profile")
def profile_save(request: Request, old_password: str = Form(...), new_password: str = Form(...),
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not verify_password(old_password, user.password_hash):
        flash(request, "Текущий пароль неверный", "error")
    elif len(new_password) < 6:
        flash(request, "Новый пароль — минимум 6 символов", "error")
    else:
        user.password_hash = hash_password(new_password)
        db.commit()
        flash(request, "Пароль изменён")
    return RedirectResponse("/profile", status_code=303)
