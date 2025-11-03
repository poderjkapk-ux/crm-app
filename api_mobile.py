# api_mobile.py

import logging
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy import select, or_

from aiogram import Bot, html as aiogram_html
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
# --- НОВЫЙ ИМПОРТ: для клавиатуры ---
from aiogram.utils.keyboard import InlineKeyboardBuilder, InlineKeyboardButton

from models import (
    Employee, Order, Table, OrderStatus, OrderStatusHistory, Settings, Product,
    Category
)
from dependencies import get_db_session
from notification_manager import notify_all_parties_on_status_change
from admin_handlers import parse_products_string

# --- Схемы данных (Pydantic) ---

# (Схемы SetPasswordRequest, LoginRequest, RoleSchema, EmployeeSchema, LoginResponse - без изменений)

class SetPasswordRequest(BaseModel):
    phone_number: str
    password: str

class LoginRequest(BaseModel):
    phone_number: str
    password: str

class RoleSchema(BaseModel):
    name: str
    can_manage_orders: bool
    can_be_assigned: bool
    can_serve_tables: bool
    class Config: orm_mode = True

class EmployeeSchema(BaseModel):
    id: int
    full_name: str
    phone_number: Optional[str]
    is_on_shift: bool
    role: RoleSchema
    class Config: orm_mode = True

class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    employee: EmployeeSchema

# (Схемы OrderStatusSchema, OrderBriefSchema, TableSchema, TaskResponseSchema, SetStatusRequest - без изменений)

class OrderStatusSchema(BaseModel):
    id: int
    name: str
    # --- ДОБАВЛЕНО: Флаги для UI ---
    is_completed_status: bool
    is_cancelled_status: bool
    # -----------------------------
    class Config: orm_mode = True

class OrderBriefSchema(BaseModel):
    id: int
    total_price: int
    address: Optional[str]
    is_delivery: bool
    order_type: str
    status: OrderStatusSchema
    class Config: orm_mode = True

class TableSchema(BaseModel):
    id: int
    name: str
    class Config: orm_mode = True

class TaskResponseSchema(BaseModel):
    courier_orders: List[OrderBriefSchema]
    waiter_tables: List[TableSchema]

class SetStatusRequest(BaseModel):
    status_id: int

class ProductDetailSchema(BaseModel):
    name: str
    quantity: int
    price: int
    
class OrderDetailSchema(OrderBriefSchema):
    customer_name: str
    phone_number: Optional[str]
    delivery_time: Optional[str]
    products: List[ProductDetailSchema]
    
class TableDetailSchema(TableSchema):
    active_orders: List[OrderBriefSchema]
    
class ProductSchema(BaseModel):
    id: int
    name: str
    description: Optional[str]
    image_url: Optional[str]
    price: int
    category_id: int
    class Config: orm_mode = True

class CategorySchema(BaseModel):
    id: int
    name: str
    sort_order: int
    class Config: orm_mode = True

class InHouseMenuSchema(BaseModel):
    categories: List[CategorySchema]
    products: List[ProductSchema]

class CartItemSchema(BaseModel):
    product_id: int
    quantity: int

class CreateOrderRequest(BaseModel):
    table_id: int
    items: List[CartItemSchema]

# --- НОВАЯ СХЕМА ДЛЯ РЕДАКТИРОВАНИЯ ---
class UpdateOrderRequest(BaseModel):
    """
    Запрос на ПОЛНОЕ обновление состава заказа.
    Приложение присылает новый полный список продуктов.
    """
    items: List[CartItemSchema]
# --------------------------------------


# --- Настройка API ---
router = APIRouter(
    prefix="/api/mobile/v1",
    tags=["Mobile API v1"],
)

log = logging.getLogger(__name__)

# --- Аутентификация ---

api_key_header = APIKeyHeader(name="Authorization")

async def get_current_employee(
    token_header: str = Depends(api_key_header), 
    session: AsyncSession = Depends(get_db_session)
) -> Employee:
    # (без изменений)
    if not token_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, 
            detail="Invalid token scheme. Use 'Bearer <token>'."
        )
    token = token_header.replace("Bearer ", "")
    stmt = (
        select(Employee)
        .where(Employee.api_token == token)
        .options(joinedload(Employee.role), selectinload(Employee.assigned_tables))
    )
    employee = (await session.execute(stmt)).scalar_one_or_none()
    if not employee:
        log.warning(f"Failed auth attempt with token: {token[:10]}...")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, 
            detail="Invalid or expired token"
        )
    return employee

async def get_bot_instances_from_settings(session: AsyncSession) -> tuple[Bot | None, Bot | None]:
    # (без изменений)
    settings = await session.get(Settings, 1)
    if not settings or not settings.admin_bot_token or not settings.client_bot_token:
        log.warning("API не может отправить уведомления: токены ботов не настроены в БД.")
        return None, None
    admin_bot = Bot(token=settings.admin_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    client_bot = Bot(token=settings.client_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    return admin_bot, client_bot

async def _parse_and_fetch_products(products_str: str, session: AsyncSession) -> List[ProductDetailSchema]:
    # (без изменений)
    products_dict = parse_products_string(products_str)
    if not products_dict:
        return []
    product_names = list(products_dict.keys())
    products_res = await session.execute(
        select(Product.name, Product.price).where(Product.name.in_(product_names))
    )
    prices_map = {p.name: p.price for p in products_res}
    detailed_list = []
    for name, quantity in products_dict.items():
        detailed_list.append(
            ProductDetailSchema(
                name=name,
                quantity=quantity,
                price=prices_map.get(name, 0)
            )
        )
    return detailed_list

async def _create_order_from_cart(items: List[CartItemSchema], session: AsyncSession) -> tuple[int, str]:
    # (без изменений)
    if not items:
        return 0, ""
    product_ids = [item.product_id for item in items]
    quantity_map = {item.product_id: item.quantity for item in items}
    products_res = await session.execute(
        select(Product).where(Product.id.in_(product_ids), Product.is_active == True)
    )
    products_map = {p.id: p for p in products_res.scalars().all()}
    total_price = 0
    product_strings = []
    for item in items:
        product = products_map.get(item.product_id)
        quantity = item.quantity
        if product and quantity > 0:
            total_price += product.price * quantity
            product_strings.append(f"{product.name} x {quantity}")
        else:
            log.warning(f"Invalid product_id {item.product_id} or quantity {quantity} in create order request")
    return total_price, ", ".join(product_strings)


# --- Эндпоинты (Пути) ---

@router.post("/set_password", response_model=EmployeeSchema)
async def set_initial_password(
    data: SetPasswordRequest, 
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    stmt = select(Employee).where(Employee.phone_number == data.phone_number)
    employee = (await session.execute(stmt)).scalar_one_or_none()
    if not employee:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, 
            detail="Employee with this phone number not found"
        )
    if employee.password_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail="Password already set. Use /login or contact admin."
        )
    employee.set_password(data.password)
    log.info(f"Employee {employee.full_name} (ID: {employee.id}) has set a new password.")
    await session.commit()
    await session.refresh(employee, ['role'])
    return EmployeeSchema.from_orm(employee)


@router.post("/login", response_model=LoginResponse)
async def login_for_access_token(
    form_data: LoginRequest, 
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    stmt = (
        select(Employee)
        .where(Employee.phone_number == form_data.phone_number)
        .options(joinedload(Employee.role))
    )
    employee = (await session.execute(stmt)).scalar_one_or_none()
    if not employee or not employee.check_password(form_data.password):
        log.warning(f"Failed login attempt for phone: {form_data.phone_number}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect phone number or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = employee.refresh_api_token()
    await session.commit()
    log.info(f"Employee {employee.full_name} (ID: {employee.id}) logged in successfully.")
    return LoginResponse(
        access_token=token, 
        employee=EmployeeSchema.from_orm(employee)
    )

# --- Защищенные эндпоинты ---

@router.get("/me", response_model=EmployeeSchema)
async def read_users_me(
    employee: Employee = Depends(get_current_employee)
):
    # (без изменений)
    return employee

@router.post("/toggle_shift", response_model=EmployeeSchema)
async def toggle_employee_shift(
    employee: Employee = Depends(get_current_employee),
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    employee.is_on_shift = not employee.is_on_shift
    action = "started" if employee.is_on_shift else "ended"
    log.info(f"Employee {employee.full_name} (ID: {employee.id}) {action} shift.")
    await session.commit()
    await session.refresh(employee) 
    return employee

@router.post("/logout")
async def logout(
    employee: Employee = Depends(get_current_employee),
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    log.info(f"Employee {employee.full_name} (ID: {employee.id}) logging out.")
    employee.api_token = None
    await session.commit()
    return {"message": "Logout successful"}

@router.get("/tasks", response_model=TaskResponseSchema)
async def get_my_tasks(
    employee: Employee = Depends(get_current_employee),
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    courier_orders = []
    waiter_tables = []
    if not employee.is_on_shift:
        return TaskResponseSchema(courier_orders=[], waiter_tables=[])
    if employee.role.can_be_assigned:
        final_statuses_res = await session.execute(
            select(OrderStatus.id).where(
                or_(OrderStatus.is_completed_status == True, OrderStatus.is_cancelled_status == True)
            )
        )
        final_status_ids = final_statuses_res.scalars().all()
        orders_stmt = (
            select(Order)
            .where(
                Order.courier_id == employee.id,
                Order.status_id.not_in(final_status_ids)
            )
            .options(joinedload(Order.status))
            .order_by(Order.id.desc())
        )
        courier_orders = (await session.execute(orders_stmt)).scalars().all()
    if employee.role.can_serve_tables:
        waiter_tables = employee.assigned_tables
    return TaskResponseSchema(
        courier_orders=courier_orders, 
        waiter_tables=waiter_tables
    )

@router.get("/orders/{order_id}/details", response_model=OrderDetailSchema)
async def get_order_details(
    order_id: int,
    employee: Employee = Depends(get_current_employee),
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    order = await session.get(
        Order, 
        order_id, 
        options=[
            joinedload(Order.status), 
            joinedload(Order.table)
        ]
    )
    if not order:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Order not found")
    is_operator = employee.role.can_manage_orders
    is_assigned_courier = (
        employee.role.can_be_assigned and 
        order.courier_id == employee.id
    )
    is_assigned_waiter = (
        employee.role.can_serve_tables and
        order.table_id and
        order.table in employee.assigned_tables
    )
    if not (is_operator or is_assigned_courier or is_assigned_waiter):
        log.warning(f"Access denied: Employee {employee.id} tried to access order {order.id}")
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="You do not have access to this order")
    products_list = await _parse_and_fetch_products(order.products, session)
    return OrderDetailSchema(
        id=order.id,
        total_price=order.total_price,
        address=order.address,
        is_delivery=order.is_delivery,
        order_type=order.order_type,
        status=order.status,
        customer_name=order.customer_name,
        phone_number=order.phone_number,
        delivery_time=order.delivery_time,
        products=products_list
    )

@router.get("/tables/{table_id}/details", response_model=TableDetailSchema)
async def get_table_details(
    table_id: int,
    employee: Employee = Depends(get_current_employee),
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    if not employee.role.can_serve_tables:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only waiters can access table details")
    table = next((t for t in employee.assigned_tables if t.id == table_id), None)
    if not table:
        log.warning(f"Access denied: Waiter {employee.id} tried to access table {table_id}")
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="You are not assigned to this table")
    final_statuses_res = await session.execute(
        select(OrderStatus.id).where(
            or_(OrderStatus.is_completed_status == True, OrderStatus.is_cancelled_status == True)
        )
    )
    final_status_ids = final_statuses_res.scalars().all()
    active_orders_stmt = (
        select(Order)
        .where(
            Order.table_id == table_id,
            Order.status_id.not_in(final_status_ids)
        )
        .options(joinedload(Order.status))
        .order_by(Order.id.desc())
    )
    active_orders = (await session.execute(active_orders_stmt)).scalars().all()
    return TableDetailSchema(
        id=table.id,
        name=table.name,
        active_orders=active_orders
    )

@router.post("/orders/{order_id}/status", response_model=OrderBriefSchema)
async def set_order_status(
    order_id: int,
    request: SetStatusRequest,
    employee: Employee = Depends(get_current_employee),
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    order = await session.get(Order, order_id, options=[
        joinedload(Order.status), 
        joinedload(Order.table)
    ])
    new_status = await session.get(OrderStatus, request.status_id)
    if not order or not new_status:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Order or Status not found")
    if order.status_id == new_status.id:
        return order 
    actor_info = f"{employee.role.name}: {employee.full_name}"
    is_courier = (
        employee.role.can_be_assigned and 
        order.courier_id == employee.id
    )
    is_waiter = (
        employee.role.can_serve_tables and
        order.table_id and
        order.table in employee.assigned_tables
    )
    is_operator = employee.role.can_manage_orders
    can_set_status = False
    if is_courier and new_status.visible_to_courier:
        can_set_status = True
    elif is_waiter and new_status.visible_to_waiter:
        can_set_status = True
    elif is_operator and new_status.visible_to_operator:
        can_set_status = True
    if not can_set_status:
        log.warning(f"Employee {employee.id} ({actor_info}) tried to set status {new_status.id} on order {order.id} without permission.")
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="You do not have permission to set this status")
    old_status_name = order.status.name
    order.status_id = new_status.id
    session.add(OrderStatusHistory(
        order_id=order.id, 
        status_id=new_status.id, 
        actor_info=actor_info
    ))
    if new_status.is_completed_status or new_status.is_cancelled_status:
        if is_courier:
            order.completed_by_courier_id = employee.id
            log.info(f"Order {order.id} completed by courier {employee.id}")
        if employee.current_order_id == order_id:
            employee.current_order_id = None
    await session.commit()
    await session.refresh(order, ['status'])
    admin_bot, client_bot = await get_bot_instances_from_settings(session)
    if admin_bot:
        try:
            await notify_all_parties_on_status_change(
                order=order,
                old_status_name=old_status_name,
                actor_info=actor_info,
                admin_bot=admin_bot,
                client_bot=client_bot,
                session=session
            )
        except Exception as e:
            log.error(f"API failed to send notifications for order {order.id}: {e}")
        finally:
            await admin_bot.session.close()
            if client_bot:
                await client_bot.session.close()
    log.info(f"Employee {employee.id} set status {new_status.name} for order {order.id}")
    return order

@router.get("/menu/in_house", response_model=InHouseMenuSchema)
async def get_in_house_menu_for_app(
    employee: Employee = Depends(get_current_employee),
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    if not employee.role.can_serve_tables:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only waiters can access this menu")
    categories_res = await session.execute(
        select(Category)
        .where(Category.show_in_restaurant == True)
        .order_by(Category.sort_order, Category.name)
    )
    categories = categories_res.scalars().all()
    products_res = await session.execute(
        select(Product)
        .join(Category)
        .where(Product.is_active == True, Category.show_in_restaurant == True)
    )
    products = products_res.scalars().all()
    return InHouseMenuSchema(categories=categories, products=products)


@router.post("/orders/create_in_house", response_model=OrderBriefSchema)
async def create_in_house_order(
    request: CreateOrderRequest,
    employee: Employee = Depends(get_current_employee),
    session: AsyncSession = Depends(get_db_session)
):
    # (без изменений)
    if not employee.role.can_serve_tables:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only waiters can create in-house orders")
    table = next((t for t in employee.assigned_tables if t.id == request.table_id), None)
    if not table:
        log.warning(f"Access denied: Waiter {employee.id} tried to create order for table {request.table_id}")
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="You are not assigned to this table")
    if not request.items:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Cart cannot be empty")
    total_price, products_str = await _create_order_from_cart(request.items, session)
    if total_price == 0 or not products_str:
         raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Invalid items in cart")
    processing_status_res = await session.execute(
        select(OrderStatus).where(OrderStatus.name == "В обробці").limit(1)
    )
    processing_status = processing_status_res.scalar_one_or_none()
    status_id_to_set = processing_status.id if processing_status else 1
    order = Order(
        customer_name=f"Стіл: {table.name}",
        phone_number=f"table_{table.id}",
        products=products_str,
        total_price=total_price,
        is_delivery=False,
        delivery_time="In House",
        order_type="in_house",
        table_id=table.id,
        status_id=status_id_to_set, 
        accepted_by_waiter_id=employee.id
    )
    session.add(order)
    await session.commit()
    await session.refresh(order)
    actor_info = f"Офіціант (створив): {employee.full_name}"
    history_entry = OrderStatusHistory(
        order_id=order.id,
        status_id=order.status_id,
        actor_info=actor_info
    )
    session.add(history_entry)
    await session.commit()
    admin_bot, _ = await get_bot_instances_from_settings(session)
    if admin_bot:
        settings = await session.get(Settings, 1)
        if settings and settings.admin_chat_id:
            try:
                admin_chat_id = int(settings.admin_chat_id)
                order_details_text = (
                    f"✅ <b>Замовлення #{order.id} СТВОРЕНО ОФІЦІАНТОМ (API)</b>\n"
                    f"<b>Стіл:</b> {aiogram_html.bold(table.name)}\n"
                    f"<b>Офіціант:</b> {aiogram_html.quote(employee.full_name)}\n\n"
                    f"<b>Склад:</b>\n- " + aiogram_html.quote(products_str.replace(", ", "\n- ")) +
                    f"\n\n<b>Сума:</b> {total_price} грн"
                )
                await admin_bot.send_message(
                    admin_chat_id, 
                    order_details_text
                )
            except Exception as e:
                log.error(f"API failed to send kitchen notification for order {order.id}: {e}")
            finally:
                await admin_bot.session.close()
    await session.refresh(order, ['status'])
    return order


# --- НОВЫЙ ЭНДПОИНТ: РЕДАКТИРОВАНИЕ СОСТАВА ЗАКАЗА ---
@router.put("/orders/{order_id}/items", response_model=OrderDetailSchema)
async def update_order_items(
    order_id: int,
    request: UpdateOrderRequest,
    employee: Employee = Depends(get_current_employee),
    session: AsyncSession = Depends(get_db_session)
):
    """
    Полностью заменяет состав (продукты) существующего заказа.
    Доступно операторам И назначенным официантам для 'in_house' заказов.
    """
    
    # 1. Загружаем заказ
    order = await session.get(Order, order_id, options=[
        joinedload(Order.status), 
        joinedload(Order.table) # Нужен для проверки прав
    ])
    if not order:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Order not found")

    # 2. Проверяем права доступа
    actor_info = f"Ред. (API): {employee.full_name}"
    is_operator = employee.role.can_manage_orders
    is_assigned_waiter = (
        employee.role.can_serve_tables and
        order.order_type == "in_house" and # Только для заказов в зале
        order.table in employee.assigned_tables
    )

    if not (is_operator or is_assigned_waiter):
        log.warning(f"Access denied: Employee {employee.id} tried to *edit* order {order.id}")
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="You do not have permission to edit this order")

    # 3. Проверяем, что заказ не "финальный"
    if order.status.is_completed_status or order.status.is_cancelled_status:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=f"Cannot edit a finalized order (status: {order.status.name})")

    # 4. Обрабатываем новый состав
    # (Мы можем передать пустой список, чтобы "очистить" заказ)
    if not request.items:
        total_price = 0
        products_str = ""
    else:
        total_price, products_str = await _create_order_from_cart(request.items, session)

    if not products_str and total_price == 0 and request.items:
         raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Invalid items in cart")
    
    old_products = order.products
    old_price = order.total_price
    
    order.products = products_str
    order.total_price = total_price
    
    # 5. Добавляем в историю
    history_entry = OrderStatusHistory(
        order_id=order.id,
        status_id=order.status_id, # Статус не меняем, но фиксируем действие
        actor_info=actor_info
    )
    session.add(history_entry)
    await session.commit()
    
    # 6. Отправляем уведомление на кухню/в админ-чат
    admin_bot, _ = await get_bot_instances_from_settings(session)
    if admin_bot:
        settings = await session.get(Settings, 1)
        if settings and settings.admin_chat_id:
            try:
                admin_chat_id = int(settings.admin_chat_id)
                
                # Текст для админа
                admin_text = (
                    f"🔄 <b>СКЛАД ЗАМОВЛЕННЯ #{order.id} ЗМІНЕНО!</b>\n"
                    f"<b>Ким:</b> {aiogram_html.quote(actor_info)}\n"
                    f"<b>Стіл:</b> {aiogram_html.bold(order.table.name if order.table else 'N/A')}\n\n"
                    f"<b>Старий склад ({old_price} грн):</b>\n- {aiogram_html.quote(old_products.replace(', ', '\n- '))}\n\n"
                    f"<b>НОВИЙ склад ({total_price} грн):</b>\n- {aiogram_html.quote(products_str.replace(', ', '\n- '))}"
                )
                
                # Кнопка для админа, чтобы сразу посмотреть
                kb_admin = InlineKeyboardBuilder()
                kb_admin.row(InlineKeyboardButton(text="⚙️ Керувати замовленням", callback_data=f"waiter_manage_order_{order.id}"))

                await admin_bot.send_message(
                    admin_chat_id, 
                    admin_text,
                    reply_markup=kb_admin.as_markup()
                )
            except Exception as e:
                log.error(f"API failed to send kitchen *update* notification for order {order.id}: {e}")
            finally:
                await admin_bot.session.close()

    # 7. Возвращаем обновленный OrderDetail
    await session.refresh(order, ['status'])
    new_products_list = await _parse_and_fetch_products(order.products, session)

    return OrderDetailSchema(
        id=order.id,
        total_price=order.total_price,
        address=order.address,
        is_delivery=order.is_delivery,
        order_type=order.order_type,
        status=order.status,
        customer_name=order.customer_name,
        phone_number=order.phone_number,
        delivery_time=order.delivery_time,
        products=new_products_list
    )