import os
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import quote
from uuid import uuid4

import psycopg2
from dotenv import load_dotenv
from flask import Flask, redirect, render_template, request, url_for
from werkzeug.utils import secure_filename

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "kamystore-dev-key")

UPLOAD_PRODUCTOS_DIR = os.path.join(app.root_path, "static", "img", "productos")
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def get_db_connection():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("Falta DATABASE_URL en el archivo .env")
    return psycopg2.connect(database_url)


def to_decimal(val, default="0"):
    if val is None or str(val).strip() == "":
        return Decimal(default)
    return Decimal(str(val).strip())


def redondear_moneda(val):
    return to_decimal(val, "0").quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def parse_optional_int(val):
    if val is None or str(val).strip() == "":
        return None
    return int(str(val).strip())


def asegurar_columnas_productos(cur):
    cur.execute("ALTER TABLE productos ADD COLUMN IF NOT EXISTS codigo VARCHAR(80);")
    cur.execute("ALTER TABLE productos ADD COLUMN IF NOT EXISTS costo NUMERIC(12,2) NOT NULL DEFAULT 0;")
    cur.execute("ALTER TABLE productos ADD COLUMN IF NOT EXISTS precio_credito NUMERIC(12,2);")
    cur.execute("ALTER TABLE productos ADD COLUMN IF NOT EXISTS imagen VARCHAR(255);")


def obtener_saldo_efectivo_actual(cur):
    cur.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN tipo = 'entrada' THEN monto ELSE 0 END), 0)
            - COALESCE(SUM(CASE WHEN tipo = 'salida' THEN monto ELSE 0 END), 0)
        FROM movimientos_caja
        WHERE metodo = 'efectivo';
        """
    )
    return redondear_moneda(to_decimal(cur.fetchone()[0], "0"))


def obtener_efectivo_disponible(cur):
    saldo = obtener_saldo_efectivo_actual(cur)
    return saldo if saldo > Decimal("0.00") else Decimal("0.00")


def obtener_precio_por_tipo_venta(tipo_pago, precio_contado, precio_fiado=None):
    contado = to_decimal(precio_contado, "0")
    fiado = to_decimal(precio_fiado, "0") if precio_fiado is not None else contado
    if tipo_pago == "credito" and fiado > 0:
        return fiado
    return contado


def calcular_ganancia_compra(cantidad, costo_unitario, precio_venta):
    cant = to_decimal(cantidad, "0")
    costo = to_decimal(costo_unitario, "0")
    precio = to_decimal(precio_venta, "0")
    if cant <= 0 or costo <= 0 or precio <= 0:
        return Decimal("0.00")
    return redondear_moneda((precio - costo) * cant)


def calcular_ganancia_venta(cantidad, precio_unitario, costo_producto):
    cant = to_decimal(cantidad, "0")
    precio_unit = to_decimal(precio_unitario, "0")
    costo = to_decimal(costo_producto, "0")
    if cant <= 0:
        return Decimal("0.00")
    return redondear_moneda((precio_unit - costo) * cant)


def guardar_imagen_producto(file_storage):
    if not file_storage or not file_storage.filename:
        return None
    nombre_seguro = secure_filename(file_storage.filename)
    _, ext = os.path.splitext(nombre_seguro)
    ext = ext.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError("Formato de imagen no permitido. Usa PNG, JPG, JPEG, WEBP o GIF.")
    os.makedirs(UPLOAD_PRODUCTOS_DIR, exist_ok=True)
    nombre_archivo = f"{uuid4().hex}{ext}"
    ruta_absoluta = os.path.join(UPLOAD_PRODUCTOS_DIR, nombre_archivo)
    file_storage.save(ruta_absoluta)
    return f"/static/img/productos/{nombre_archivo}"


def construir_recibo_y_whatsapp(cur, venta_id):
    cur.execute(
        """
        SELECT
            v.id,
            COALESCE(c.nombre, 'Cliente sin registrar'),
            COALESCE(c.telefono, ''),
            v.tipo_pago,
            v.total,
            v.monto_pagado,
            v.saldo_pendiente,
            v.estado,
            v.fecha
        FROM ventas v
        LEFT JOIN clientes c ON c.id = v.cliente_id
        WHERE v.id = %s;
        """,
        (venta_id,),
    )
    venta = cur.fetchone()
    if not venta:
        return None, None, None

    cur.execute(
        """
        SELECT
            p.nombre,
            dv.cantidad,
            dv.precio_unitario,
            dv.subtotal
        FROM detalle_ventas dv
        JOIN productos p ON p.id = dv.producto_id
        WHERE dv.venta_id = %s
        ORDER BY dv.id ASC;
        """,
        (venta_id,),
    )
    items_venta = cur.fetchall()

    lineas = [
        f"*Kamy Store · Recibo de Venta #{venta[0]}*",
        f"Fecha: {venta[8]}",
        f"Cliente: {venta[1]}",
        f"Tipo: {'Crédito / Fiado' if venta[3] == 'credito' else 'Contado'}",
        "",
        "*Detalle:*",
    ]
    for it in items_venta:
        lineas.append(f"• {it[0]} (x{it[1]}) - C$ {it[3]}")

    lineas.append("")
    lineas.append(f"*Total: C$ {venta[4]}*")
    lineas.append(f"Pagado/Abonado: C$ {venta[5]}")
    if to_decimal(venta[6]) > 0:
        lineas.append(f"*Saldo pendiente: C$ {venta[6]}*")
    lineas.append("¡Gracias por tu compra!")

    mensaje_codificado = quote("\n".join(lineas), safe="")
    digitos_tel = "".join(ch for ch in (venta[2] or "") if ch.isdigit())
    if len(digitos_tel) == 8:
        digitos_tel = "505" + digitos_tel

    whatsapp_url = (
        f"https://wa.me/{digitos_tel}?text={mensaje_codificado}"
        if digitos_tel
        else f"https://wa.me/?text={mensaje_codificado}"
    )

    return venta, items_venta, whatsapp_url


@app.route("/")
def index():
    conn = get_db_connection()
    cur = conn.cursor()
    asegurar_columnas_productos(cur)

    efectivo_disponible = obtener_efectivo_disponible(cur)

    cur.execute("SELECT id, nombre, COALESCE(telefono, '') FROM clientes ORDER BY nombre ASC;")
    lista_clientes = cur.fetchall()

    cur.execute(
        """
        SELECT
            id,
            nombre,
            precio,
            stock,
            COALESCE(precio_credito, precio),
            COALESCE(codigo, ''),
            COALESCE(categoria, ''),
            imagen
        FROM productos
        WHERE activo = TRUE
        ORDER BY nombre ASC;
        """
    )
    lista_productos = cur.fetchall()

    cur.execute(
        """
        SELECT
            v.id,
            COALESCE(c.nombre, 'Cliente sin registrar'),
            v.tipo_pago,
            v.total,
            v.monto_pagado,
            v.saldo_pendiente,
            v.estado,
            v.fecha
        FROM ventas v
        LEFT JOIN clientes c ON c.id = v.cliente_id
        ORDER BY v.id DESC
        LIMIT 15;
        """
    )
    lista_ventas = cur.fetchall()

    cur.close()
    conn.close()

    return render_template(
        "index.html",
        efectivo_disponible=efectivo_disponible,
        lista_clientes=lista_clientes,
        lista_productos=lista_productos,
        lista_ventas=lista_ventas,
    )


@app.route("/recibo/<int:venta_id>")
def recibo_venta(venta_id):
    conn = get_db_connection()
    cur = conn.cursor()
    venta, items_venta, whatsapp_url = construir_recibo_y_whatsapp(cur, venta_id)
    cur.close()
    conn.close()

    if not venta:
        return "Recibo de venta no encontrado", 404

    return render_template(
        "recibo.html",
        venta=venta,
        items_venta=items_venta,
        whatsapp_url=whatsapp_url,
    )


@app.route("/caja")
def caja():
    conn = get_db_connection()
    cur = conn.cursor()

    efectivo_disponible = obtener_efectivo_disponible(cur)

    cur.execute(
        """
        SELECT COALESCE(SUM(monto), 0)
        FROM movimientos_caja
        WHERE tipo = 'entrada' AND motivo = 'inversion_propia';
        """
    )
    total_inversion_propia = cur.fetchone()[0]

    cur.execute("SELECT COALESCE(SUM(total), 0) FROM ventas;")
    total_ventas = cur.fetchone()[0]

    cur.execute("SELECT COALESCE(SUM(saldo_pendiente), 0) FROM ventas WHERE saldo_pendiente > 0;")
    total_por_cobrar = cur.fetchone()[0]

    cur.execute(
        """
        SELECT id, tipo, motivo, monto, venta_id, abono_id, compra_id, concepto, fecha
        FROM movimientos_caja
        ORDER BY id DESC
        LIMIT 30;
        """
    )
    movimientos = cur.fetchall()

    cur.close()
    conn.close()

    return render_template(
        "caja.html",
        efectivo_disponible=efectivo_disponible,
        total_inversion_propia=total_inversion_propia,
        total_ventas=total_ventas,
        total_por_cobrar=total_por_cobrar,
        movimientos=movimientos,
    )


@app.route("/caja/movimiento", methods=["POST"])
def movimiento_caja_manual():
    motivo = request.form.get("motivo", "").strip().lower()
    metodo = request.form.get("metodo", "efectivo").strip().lower()
    if metodo not in ("efectivo", "transferencia"):
        metodo = "efectivo"

    monto = redondear_moneda(to_decimal(request.form.get("monto")))
    venta_id = parse_optional_int(request.form.get("venta_id"))
    abono_id = parse_optional_int(request.form.get("abono_id"))
    compra_id = parse_optional_int(request.form.get("compra_id"))
    concepto_input = request.form.get("concepto", "").strip()

    if monto <= Decimal("0.00"):
        return "El monto debe ser mayor que 0", 400

    if motivo in ("venta", "abono", "inversion_propia"):
        tipo = "entrada"
    elif motivo in ("compra", "gasto_retiro"):
        tipo = "salida"
    else:
        return "Motivo de movimiento no válido", 400

    conn = get_db_connection()
    cur = conn.cursor()

    if tipo == "salida" and metodo == "efectivo":
        efectivo_actual = obtener_efectivo_disponible(cur)
        if monto > efectivo_actual:
            cur.close()
            conn.close()
            return (
                f"No hay suficiente efectivo en caja (disponible: C$ {efectivo_actual})",
                400,
            )

    etiquetas = {
        "venta": f"Entrada por venta #{venta_id}" if venta_id else "Entrada por venta",
        "abono": f"Abono a venta #{venta_id}" if venta_id else "Abono de cliente",
        "inversion_propia": "Inversión propia",
        "compra": f"Salida por compra #{compra_id}" if compra_id else "Salida por compra",
        "gasto_retiro": "Salida por gasto o retiro de efectivo",
    }
    concepto = concepto_input or etiquetas[motivo]

    cur.execute(
        """
        INSERT INTO movimientos_caja (tipo, motivo, metodo, monto, venta_id, abono_id, compra_id, concepto)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
        """,
        (tipo, motivo, metodo, monto, venta_id, abono_id, compra_id, concepto),
    )
    conn.commit()
    cur.close()
    conn.close()
    return redirect(url_for("caja"))


@app.route("/productos", methods=["GET", "POST"])
def productos():
    conn = get_db_connection()
    cur = conn.cursor()
    asegurar_columnas_productos(cur)

    if request.method == "POST":
        codigo = request.form.get("codigo", "").strip() or None
        nombre = request.form["nombre"].strip()
        categoria = request.form.get("categoria", "").strip() or None
        costo = redondear_moneda(to_decimal(request.form.get("costo", "0")))
        precio = redondear_moneda(to_decimal(request.form["precio"]))
        precio_cred_raw = request.form.get("precio_credito", "").strip()
        precio_credito = redondear_moneda(to_decimal(precio_cred_raw)) if precio_cred_raw else precio
        stock = redondear_moneda(to_decimal(request.form.get("stock", "0")))
        stock_minimo = redondear_moneda(to_decimal(request.form.get("stock_minimo", "0")))

        try:
            imagen = guardar_imagen_producto(request.files.get("imagen"))
        except ValueError as exc:
            cur.close()
            conn.close()
            return str(exc), 400

        cur.execute(
            """
            INSERT INTO productos (codigo, nombre, categoria, costo, precio, precio_credito, stock, stock_minimo, imagen, activo)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE);
            """,
            (codigo, nombre, categoria, costo, precio, precio_credito, stock, stock_minimo, imagen),
        )
        conn.commit()
        cur.close()
        conn.close()
        return redirect(url_for("productos"))

    cur.execute(
        """
        SELECT
            id,
            codigo,
            nombre,
            categoria,
            costo,
            precio,
            COALESCE(precio_credito, precio),
            stock,
            stock_minimo,
            imagen,
            activo
        FROM productos
        ORDER BY id DESC;
        """
    )
    items = cur.fetchall()
    cur.close()
    conn.close()

    total_unidades_disponibles = Decimal("0.00")
    total_invertido_productos = Decimal("0.00")
    for row in items:
        precio_prod = redondear_moneda(to_decimal(row[5], "0"))
        stock_prod = redondear_moneda(to_decimal(row[7], "0"))
        if stock_prod > Decimal("0.00"):
            total_unidades_disponibles = redondear_moneda(total_unidades_disponibles + stock_prod)
            total_invertido_productos = redondear_moneda(
                total_invertido_productos + (stock_prod * precio_prod)
            )

    return render_template(
        "productos.html",
        items=items,
        total_unidades_disponibles=total_unidades_disponibles,
        total_invertido_productos=total_invertido_productos,
    )


@app.route("/clientes", methods=["GET", "POST"])
def clientes():
    buscar = request.args.get("buscar", "").strip()
    conn = get_db_connection()
    cur = conn.cursor()

    if request.method == "POST":
        nombre = request.form["nombre"].strip()
        telefono = request.form.get("telefono", "").strip() or None
        direccion = request.form.get("direccion", "").strip() or None
        notas = request.form.get("notas", "").strip() or None

        cur.execute(
            """
            INSERT INTO clientes (nombre, telefono, direccion, notas)
            VALUES (%s, %s, %s, %s);
            """,
            (nombre, telefono, direccion, notas),
        )
        conn.commit()
        cur.close()
        conn.close()
        return redirect(url_for("clientes"))

    if buscar:
        like_pattern = f"%{buscar}%"
        cur.execute(
            """
            SELECT
                c.id,
                c.nombre,
                c.telefono,
                c.direccion,
                c.notas,
                COALESCE(SUM(v.total), 0) AS total_comprado,
                COALESCE(SUM(v.saldo_pendiente), 0) AS saldo_pendiente
            FROM clientes c
            LEFT JOIN ventas v ON v.cliente_id = c.id
            WHERE c.nombre ILIKE %s OR COALESCE(c.telefono, '') ILIKE %s
            GROUP BY c.id, c.nombre, c.telefono, c.direccion, c.notas
            ORDER BY c.nombre ASC;
            """,
            (like_pattern, like_pattern),
        )
    else:
        cur.execute(
            """
            SELECT
                c.id,
                c.nombre,
                c.telefono,
                c.direccion,
                c.notas,
                COALESCE(SUM(v.total), 0) AS total_comprado,
                COALESCE(SUM(v.saldo_pendiente), 0) AS saldo_pendiente
            FROM clientes c
            LEFT JOIN ventas v ON v.cliente_id = c.id
            GROUP BY c.id, c.nombre, c.telefono, c.direccion, c.notas
            ORDER BY c.id DESC;
            """
        )
    lista_clientes = cur.fetchall()

    cur.close()
    conn.close()

    return render_template(
        "clientes.html",
        buscar=buscar,
        lista_clientes=lista_clientes,
    )


@app.route("/credito", methods=["GET"])
def credito():
    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT
            v.id AS venta_id,
            c.id AS cliente_id,
            COALESCE(c.nombre, 'Cliente sin registrar') AS cliente_nombre,
            COALESCE(c.telefono, '-') AS cliente_telefono,
            v.total,
            v.monto_pagado,
            v.saldo_pendiente,
            v.fecha
        FROM ventas v
        LEFT JOIN clientes c ON c.id = v.cliente_id
        WHERE v.saldo_pendiente > 0
        ORDER BY v.id DESC;
        """
    )
    deudas = cur.fetchall()

    cur.execute(
        """
        SELECT
            a.id,
            a.venta_id,
            COALESCE(c.nombre, 'Cliente sin registrar'),
            a.monto,
            a.nota,
            a.fecha
        FROM abonos a
        JOIN ventas v ON v.id = a.venta_id
        LEFT JOIN clientes c ON c.id = v.cliente_id
        ORDER BY a.id DESC
        LIMIT 25;
        """
    )
    historial_abonos = cur.fetchall()

    cur.close()
    conn.close()

    return render_template(
        "credito.html",
        deudas=deudas,
        historial_abonos=historial_abonos,
    )


@app.route("/abonos", methods=["POST"])
def registrar_abono():
    venta_id = int(request.form["venta_id"])
    monto = redondear_moneda(to_decimal(request.form["monto"]))
    metodo = request.form.get("metodo", "efectivo").strip().lower()
    if metodo not in ("efectivo", "transferencia"):
        metodo = "efectivo"
    nota = request.form.get("nota", "").strip() or None

    if monto <= Decimal("0.00"):
        return "El monto del abono debe ser mayor que 0", 400

    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT saldo_pendiente, monto_pagado, total, cliente_id
        FROM ventas
        WHERE id = %s;
        """,
        (venta_id,),
    )
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return "Venta no encontrada", 404

    saldo_actual, pagado_actual, total_venta, cliente_id = row
    saldo_actual = redondear_moneda(to_decimal(saldo_actual))
    pagado_actual = redondear_moneda(to_decimal(pagado_actual))

    if monto > saldo_actual:
        cur.close()
        conn.close()
        return "El abono no puede superar el saldo pendiente", 400

    nuevo_saldo = redondear_moneda(saldo_actual - monto)
    nuevo_pagado = redondear_moneda(pagado_actual + monto)
    nuevo_estado = "pagada" if nuevo_saldo == Decimal("0.00") else "pendiente"

    cur.execute(
        """
        INSERT INTO abonos (venta_id, monto, nota)
        VALUES (%s, %s, %s)
        RETURNING id;
        """,
        (venta_id, monto, nota),
    )
    abono_id = cur.fetchone()[0]

    cur.execute(
        """
        UPDATE ventas
        SET monto_pagado = %s,
            saldo_pendiente = %s,
            estado = %s
        WHERE id = %s;
        """,
        (nuevo_pagado, nuevo_saldo, nuevo_estado, venta_id),
    )

    if metodo == "efectivo":
        cur.execute(
            """
            INSERT INTO movimientos_caja (tipo, motivo, metodo, monto, concepto, venta_id, abono_id)
            VALUES ('entrada', 'abono', 'efectivo', %s, %s, %s, %s);
            """,
            (monto, f"Abono #{abono_id} a venta #{venta_id}", venta_id, abono_id),
        )

    conn.commit()
    cur.close()
    conn.close()
    return redirect(url_for("credito"))


@app.route("/ventas/nuevo-producto", methods=["POST"])
def venta_nuevo_producto():
    codigo = request.form.get("codigo", "").strip() or None
    nombre = request.form["nombre"].strip()
    categoria = request.form.get("categoria", "").strip() or None
    costo = to_decimal(request.form.get("costo", "0"))
    precio = to_decimal(request.form["precio"])
    precio_cred_raw = request.form.get("precio_credito", "").strip()
    precio_credito = to_decimal(precio_cred_raw) if precio_cred_raw else precio
    stock = to_decimal(request.form.get("stock", "1"))
    stock_minimo = to_decimal(request.form.get("stock_minimo", "0"))

    if not nombre:
        return "El nombre del producto es obligatorio", 400
    if costo <= 0:
        return "Debes indicar cuánto te costó el producto (mayor que 0)", 400
    if precio <= 0:
        return "Debes indicar el precio de contado (mayor que 0)", 400
    if precio_credito <= 0:
        return "El precio fiado debe ser mayor que 0", 400
    if stock < 0:
        return "El stock inicial no puede ser negativo", 400

    conn = get_db_connection()
    cur = conn.cursor()
    asegurar_columnas_productos(cur)

    cur.execute(
        """
        INSERT INTO productos (codigo, nombre, categoria, costo, precio, precio_credito, stock, stock_minimo, activo)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, TRUE)
        RETURNING id;
        """,
        (codigo, nombre, categoria, costo, precio, precio_credito, stock, stock_minimo),
    )
    nuevo_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()

    return redirect(url_for("ventas", nuevo_prod_id=nuevo_id))


@app.route("/ventas", methods=["GET", "POST"])
def ventas():
    conn = get_db_connection()
    cur = conn.cursor()
    asegurar_columnas_productos(cur)

    if request.method == "POST":
        cliente_raw = request.form.get("cliente_id", "").strip()
        cliente_id = int(cliente_raw) if cliente_raw else None
        tipo_pago = request.form.get("tipo_pago", "contado").strip().lower()
        metodo_pago = request.form.get("metodo_pago", "efectivo").strip().lower()

        if tipo_pago not in ("contado", "credito"):
            cur.close()
            conn.close()
            return "Tipo de venta no válido", 400

        if metodo_pago not in ("efectivo", "transferencia"):
            metodo_pago = "efectivo"

        abono_inicial = redondear_moneda(to_decimal(request.form.get("abono_inicial", "0")))

        producto_ids = request.form.getlist("producto_id")
        cantidades = request.form.getlist("cantidad")

        detalles = []
        total_venta = Decimal("0.00")

        for pid_str, cant_str in zip(producto_ids, cantidades):
            if not pid_str or not cant_str:
                continue
            cant = to_decimal(cant_str)
            if cant <= 0:
                continue

            pid = int(pid_str)
            cur.execute(
                """
                SELECT nombre, precio, COALESCE(precio_credito, precio), stock
                FROM productos
                WHERE id = %s;
                """,
                (pid,),
            )
            prod = cur.fetchone()
            if not prod:
                cur.close()
                conn.close()
                return f"Producto #{pid} no existe", 400

            nombre_prod, precio_contado, precio_fiado, stock_actual = prod
            precio_unit = obtener_precio_por_tipo_venta(tipo_pago, precio_contado, precio_fiado)
            stock_actual = to_decimal(stock_actual)

            if cant > stock_actual:
                cur.close()
                conn.close()
                return f"Stock insuficiente para {nombre_prod} (disponible: {stock_actual})", 400

            subtotal = redondear_moneda(cant * precio_unit)
            total_venta = redondear_moneda(total_venta + subtotal)
            detalles.append((pid, cant, precio_unit, subtotal))

        if not detalles:
            cur.close()
            conn.close()
            return "Debes agregar al menos un producto con cantidad mayor que 0", 400

        if tipo_pago == "contado":
            monto_pagado = total_venta
            saldo_pendiente = Decimal("0.00")
            estado = "pagada"
        else:
            if abono_inicial < Decimal("0.00") or abono_inicial > total_venta:
                cur.close()
                conn.close()
                return "El abono inicial debe estar entre 0 y el total de la venta", 400
            monto_pagado = abono_inicial
            saldo_pendiente = redondear_moneda(total_venta - monto_pagado)
            estado = "pagada" if saldo_pendiente == Decimal("0.00") else "pendiente"

        cur.execute(
            """
            INSERT INTO ventas (cliente_id, tipo_pago, total, monto_pagado, saldo_pendiente, estado)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id;
            """,
            (cliente_id, tipo_pago, total_venta, monto_pagado, saldo_pendiente, estado),
        )
        venta_id = cur.fetchone()[0]

        for pid, cant, precio_unit, subtotal in detalles:
            cur.execute(
                """
                INSERT INTO detalle_ventas (venta_id, producto_id, cantidad, precio_unitario, subtotal)
                VALUES (%s, %s, %s, %s, %s);
                """,
                (venta_id, pid, cant, precio_unit, subtotal),
            )
            cur.execute(
                """
                UPDATE productos
                SET stock = stock - %s
                WHERE id = %s;
                """,
                (cant, pid),
            )

        monto_pagado = redondear_moneda(monto_pagado)
        if monto_pagado > Decimal("0.00") and metodo_pago == "efectivo":
            motivo_caja = "venta" if tipo_pago == "contado" else "abono"
            concepto_caja = (
                f"Venta #{venta_id} al contado"
                if tipo_pago == "contado"
                else f"Abono inicial venta #{venta_id}"
            )
            cur.execute(
                """
                INSERT INTO movimientos_caja (tipo, motivo, metodo, monto, concepto, venta_id)
                VALUES ('entrada', %s, 'efectivo', %s, %s, %s);
                """,
                (motivo_caja, monto_pagado, concepto_caja, venta_id),
            )

        conn.commit()
        cur.close()
        conn.close()
        return redirect(url_for("recibo_venta", venta_id=venta_id))

    cur.execute("SELECT id, nombre FROM clientes ORDER BY nombre ASC;")
    lista_clientes = cur.fetchall()

    cur.execute(
        """
        SELECT id, nombre, precio, stock, COALESCE(precio_credito, precio)
        FROM productos
        WHERE activo = TRUE
        ORDER BY nombre ASC;
        """
    )
    lista_productos = cur.fetchall()

    cur.execute(
        """
        SELECT
            v.id,
            COALESCE(c.nombre, 'Cliente sin registrar'),
            v.tipo_pago,
            v.total,
            v.monto_pagado,
            v.saldo_pendiente,
            v.estado,
            v.fecha
        FROM ventas v
        LEFT JOIN clientes c ON c.id = v.cliente_id
        ORDER BY v.id DESC
        LIMIT 25;
        """
    )
    ventas_base = cur.fetchall()

    cur.execute(
        """
        SELECT
            dv.venta_id,
            p.nombre,
            dv.cantidad,
            dv.precio_unitario,
            dv.subtotal,
            COALESCE(p.costo, 0)
        FROM detalle_ventas dv
        JOIN productos p ON p.id = dv.producto_id
        ORDER BY dv.id DESC
        LIMIT 50;
        """
    )
    detalles_raw = cur.fetchall()

    ganancia_por_venta = {}
    detalles_recientes = []
    for venta_id, nombre_prod, cant, precio_unit, subtotal, costo_prod in detalles_raw:
        gan_item = calcular_ganancia_venta(cant, precio_unit, costo_prod)
        ganancia_por_venta[venta_id] = redondear_moneda(
            ganancia_por_venta.get(venta_id, Decimal("0.00")) + gan_item
        )
        detalles_recientes.append((venta_id, nombre_prod, cant, precio_unit, subtotal, gan_item))

    lista_ventas = [
        (
            v[0],
            v[1],
            v[2],
            v[3],
            ganancia_por_venta.get(v[0], Decimal("0.00")),
            v[4],
            v[5],
            v[6],
            v[7],
        )
        for v in ventas_base
    ]

    cur.close()
    conn.close()

    nuevo_prod_id = request.args.get("nuevo_prod_id", "").strip()

    return render_template(
        "ventas.html",
        lista_clientes=lista_clientes,
        lista_productos=lista_productos,
        lista_ventas=lista_ventas,
        detalles_recientes=detalles_recientes,
        nuevo_prod_id=nuevo_prod_id,
    )


@app.route("/compras/nuevo-producto", methods=["POST"])
def compra_nuevo_producto():
    codigo = request.form.get("codigo", "").strip() or None
    nombre = request.form["nombre"].strip()
    categoria = request.form.get("categoria", "").strip() or None
    costo = to_decimal(request.form.get("costo", "0"))
    precio = to_decimal(request.form["precio"])
    precio_cred_raw = request.form.get("precio_credito", "").strip()
    precio_credito = to_decimal(precio_cred_raw) if precio_cred_raw else precio
    stock_minimo = to_decimal(request.form.get("stock_minimo", "0"))

    if not nombre:
        return "El nombre del producto es obligatorio", 400
    if costo <= 0:
        return "Debes indicar cuánto te costó el producto (mayor que 0)", 400
    if precio <= 0:
        return "Debes indicar el precio de contado (mayor que 0)", 400
    if precio_credito <= 0:
        return "El precio fiado debe ser mayor que 0", 400

    conn = get_db_connection()
    cur = conn.cursor()
    asegurar_columnas_productos(cur)

    cur.execute(
        """
        INSERT INTO productos (codigo, nombre, categoria, costo, precio, precio_credito, stock, stock_minimo, activo)
        VALUES (%s, %s, %s, %s, %s, %s, 0, %s, TRUE)
        RETURNING id;
        """,
        (codigo, nombre, categoria, costo, precio, precio_credito, stock_minimo),
    )
    nuevo_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()

    return redirect(url_for("compras", nuevo_prod_id=nuevo_id))


@app.route("/compras", methods=["GET", "POST"])
def compras():
    conn = get_db_connection()
    cur = conn.cursor()
    asegurar_columnas_productos(cur)

    if request.method == "POST":
        proveedor = request.form.get("proveedor", "").strip() or None
        notas = request.form.get("notas", "").strip() or None
        metodo_pago = request.form.get("metodo_pago", "efectivo").strip().lower()
        if metodo_pago not in ("efectivo", "transferencia"):
            metodo_pago = "efectivo"

        producto_ids = request.form.getlist("producto_id")
        cantidades = request.form.getlist("cantidad")
        costos = request.form.getlist("costo_unitario")
        precios_venta = request.form.getlist("precio_venta")
        precios_credito = request.form.getlist("precio_credito")

        detalles = []
        total_compra = Decimal("0.00")

        for pid_str, cant_str, costo_str, precio_str, cred_str in zip(
            producto_ids, cantidades, costos, precios_venta, precios_credito
        ):
            if not pid_str or not cant_str or not costo_str or not precio_str:
                continue
            cant = to_decimal(cant_str)
            costo_unit = to_decimal(costo_str)
            precio_unit = to_decimal(precio_str)
            precio_cred_unit = to_decimal(cred_str) if cred_str.strip() else precio_unit

            if cant <= 0:
                continue
            if costo_unit <= 0 or precio_unit <= 0 or precio_cred_unit <= 0:
                cur.close()
                conn.close()
                return "El costo, precio de contado y precio fiado deben ser mayores que 0", 400

            pid = int(pid_str)
            subtotal = redondear_moneda(cant * costo_unit)
            total_compra = redondear_moneda(total_compra + subtotal)
            detalles.append((pid, cant, costo_unit, precio_unit, precio_cred_unit, subtotal))

        if not detalles:
            cur.close()
            conn.close()
            return "Debes agregar al menos un producto con cantidad, costo y precio válidos", 400

        cur.execute(
            """
            INSERT INTO compras (proveedor, total, notas)
            VALUES (%s, %s, %s)
            RETURNING id;
            """,
            (proveedor, total_compra, notas),
        )
        compra_id = cur.fetchone()[0]

        for pid, cant, costo_unit, precio_unit, precio_cred_unit, subtotal in detalles:
            cur.execute(
                """
                INSERT INTO detalle_compras (compra_id, producto_id, cantidad, costo_unitario, subtotal)
                VALUES (%s, %s, %s, %s, %s);
                """,
                (compra_id, pid, cant, costo_unit, subtotal),
            )
            cur.execute(
                """
                UPDATE productos
                SET stock = stock + %s,
                    costo = %s,
                    precio = %s,
                    precio_credito = %s
                WHERE id = %s;
                """,
                (cant, costo_unit, precio_unit, precio_cred_unit, pid),
            )

        if total_compra > Decimal("0.00") and metodo_pago == "efectivo":
            cur.execute(
                """
                INSERT INTO movimientos_caja (tipo, motivo, metodo, monto, compra_id, concepto)
                VALUES ('salida', 'compra', 'efectivo', %s, %s, %s);
                """,
                (total_compra, compra_id, f"Compra / pedido en mercado #{compra_id}"),
            )

        conn.commit()
        cur.close()
        conn.close()
        return redirect(url_for("compras"))

    cur.execute(
        """
        SELECT id, nombre, stock, COALESCE(costo, 0), COALESCE(precio, 0), COALESCE(precio_credito, precio, 0)
        FROM productos
        WHERE activo = TRUE
        ORDER BY nombre ASC;
        """
    )
    lista_productos = cur.fetchall()

    cur.execute(
        """
        SELECT
            c.id,
            c.proveedor,
            c.total,
            COALESCE(SUM((COALESCE(p.precio, 0) - dc.costo_unitario) * dc.cantidad), 0) AS ganancia_contado,
            COALESCE(SUM((COALESCE(p.precio_credito, p.precio, 0) - dc.costo_unitario) * dc.cantidad), 0) AS ganancia_fiado,
            c.notas,
            c.fecha
        FROM compras c
        LEFT JOIN detalle_compras dc ON dc.compra_id = c.id
        LEFT JOIN productos p ON p.id = dc.producto_id
        GROUP BY c.id, c.proveedor, c.total, c.notas, c.fecha
        ORDER BY c.id DESC
        LIMIT 25;
        """
    )
    lista_compras = cur.fetchall()

    cur.execute(
        """
        SELECT
            dc.compra_id,
            p.nombre,
            dc.cantidad,
            dc.costo_unitario,
            dc.subtotal,
            ((COALESCE(p.precio, 0) - dc.costo_unitario) * dc.cantidad) AS ganancia_contado,
            ((COALESCE(p.precio_credito, p.precio, 0) - dc.costo_unitario) * dc.cantidad) AS ganancia_fiado
        FROM detalle_compras dc
        JOIN productos p ON p.id = dc.producto_id
        ORDER BY dc.id DESC
        LIMIT 50;
        """
    )
    detalles_compras = cur.fetchall()

    cur.close()
    conn.close()

    nuevo_prod_id = request.args.get("nuevo_prod_id", "").strip()

    return render_template(
        "compras.html",
        lista_productos=lista_productos,
        lista_compras=lista_compras,
        detalles_compras=detalles_compras,
        nuevo_prod_id=nuevo_prod_id,
    )


@app.route("/movil", methods=["GET", "POST"])
@app.route("/movil/ventas", methods=["GET", "POST"])
def movil_ventas():
    conn = get_db_connection()
    cur = conn.cursor()
    asegurar_columnas_productos(cur)

    if request.method == "POST":
        cliente_raw = request.form.get("cliente_id", "").strip()
        cliente_id = int(cliente_raw) if cliente_raw else None
        tipo_pago = request.form.get("tipo_pago", "contado").strip().lower()
        metodo_pago = request.form.get("metodo_pago", "efectivo").strip().lower()

        if tipo_pago not in ("contado", "credito"):
            cur.close()
            conn.close()
            return "Tipo de venta no válido", 400

        if metodo_pago not in ("efectivo", "transferencia"):
            metodo_pago = "efectivo"

        abono_inicial = redondear_moneda(to_decimal(request.form.get("abono_inicial", "0")))
        producto_ids = request.form.getlist("producto_id")
        cantidades = request.form.getlist("cantidad")

        detalles = []
        total_venta = Decimal("0.00")

        for pid_str, cant_str in zip(producto_ids, cantidades):
            if not pid_str or not cant_str:
                continue
            cant = to_decimal(cant_str)
            if cant <= 0:
                continue

            pid = int(pid_str)
            cur.execute(
                """
                SELECT nombre, precio, COALESCE(precio_credito, precio), stock
                FROM productos
                WHERE id = %s;
                """,
                (pid,),
            )
            prod = cur.fetchone()
            if not prod:
                cur.close()
                conn.close()
                return f"Producto #{pid} no existe", 400

            nombre_prod, precio_contado, precio_fiado, stock_actual = prod
            precio_unit = obtener_precio_por_tipo_venta(tipo_pago, precio_contado, precio_fiado)
            stock_actual = to_decimal(stock_actual)

            if cant > stock_actual:
                cur.close()
                conn.close()
                return f"Stock insuficiente para {nombre_prod} (disponible: {stock_actual})", 400

            subtotal = redondear_moneda(cant * precio_unit)
            total_venta = redondear_moneda(total_venta + subtotal)
            detalles.append((pid, cant, precio_unit, subtotal))

        if not detalles:
            cur.close()
            conn.close()
            return "Debes agregar al menos un producto con cantidad mayor que 0", 400

        if tipo_pago == "contado":
            monto_pagado = total_venta
            saldo_pendiente = Decimal("0.00")
            estado = "pagada"
        else:
            if abono_inicial < Decimal("0.00") or abono_inicial > total_venta:
                cur.close()
                conn.close()
                return "El abono inicial debe estar entre 0 y el total de la venta", 400
            monto_pagado = abono_inicial
            saldo_pendiente = redondear_moneda(total_venta - monto_pagado)
            estado = "pagada" if saldo_pendiente == Decimal("0.00") else "pendiente"

        cur.execute(
            """
            INSERT INTO ventas (cliente_id, tipo_pago, total, monto_pagado, saldo_pendiente, estado)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id;
            """,
            (cliente_id, tipo_pago, total_venta, monto_pagado, saldo_pendiente, estado),
        )
        venta_id = cur.fetchone()[0]

        for pid, cant, precio_unit, subtotal in detalles:
            cur.execute(
                """
                INSERT INTO detalle_ventas (venta_id, producto_id, cantidad, precio_unitario, subtotal)
                VALUES (%s, %s, %s, %s, %s);
                """,
                (venta_id, pid, cant, precio_unit, subtotal),
            )
            cur.execute(
                """
                UPDATE productos
                SET stock = stock - %s
                WHERE id = %s;
                """,
                (cant, pid),
            )

        monto_pagado = redondear_moneda(monto_pagado)
        if monto_pagado > Decimal("0.00") and metodo_pago == "efectivo":
            motivo_caja = "venta" if tipo_pago == "contado" else "abono"
            concepto_caja = (
                f"Venta #{venta_id} al contado"
                if tipo_pago == "contado"
                else f"Abono inicial venta #{venta_id}"
            )
            cur.execute(
                """
                INSERT INTO movimientos_caja (tipo, motivo, metodo, monto, concepto, venta_id)
                VALUES ('entrada', %s, 'efectivo', %s, %s, %s);
                """,
                (motivo_caja, monto_pagado, concepto_caja, venta_id),
            )

        conn.commit()
        cur.close()
        conn.close()
        return redirect(url_for("movil_recibo", venta_id=venta_id))

    cur.execute("SELECT id, nombre FROM clientes ORDER BY nombre ASC;")
    lista_clientes = cur.fetchall()

    cur.execute(
        """
        SELECT id, nombre, precio, stock, COALESCE(precio_credito, precio)
        FROM productos
        WHERE activo = TRUE AND stock > 0
        ORDER BY nombre ASC;
        """
    )
    lista_productos = cur.fetchall()

    cur.close()
    conn.close()

    return render_template(
        "movil_pos.html",
        lista_clientes=lista_clientes,
        lista_productos=lista_productos,
    )


@app.route("/movil/recibo/<int:venta_id>")
def movil_recibo(venta_id):
    conn = get_db_connection()
    cur = conn.cursor()
    venta, items_venta, whatsapp_url = construir_recibo_y_whatsapp(cur, venta_id)
    cur.close()
    conn.close()

    if not venta:
        return "Recibo no encontrado", 404

    return render_template(
        "recibo.html",
        venta=venta,
        items_venta=items_venta,
        whatsapp_url=whatsapp_url,
    )


@app.route("/movil/abonos", methods=["GET", "POST"])
def movil_abonos():
    conn = get_db_connection()
    cur = conn.cursor()

    if request.method == "POST":
        venta_id = int(request.form["venta_id"])
        monto = redondear_moneda(to_decimal(request.form["monto"]))
        metodo = request.form.get("metodo", "efectivo").strip().lower()
        if metodo not in ("efectivo", "transferencia"):
            metodo = "efectivo"
        nota = request.form.get("nota", "").strip() or None

        if monto <= Decimal("0.00"):
            cur.close()
            conn.close()
            return "El monto del abono debe ser mayor que 0", 400

        cur.execute(
            """
            SELECT saldo_pendiente, monto_pagado
            FROM ventas
            WHERE id = %s;
            """,
            (venta_id,),
        )
        row = cur.fetchone()
        if not row:
            cur.close()
            conn.close()
            return "Venta no encontrada", 404

        saldo_actual = redondear_moneda(to_decimal(row[0]))
        pagado_actual = redondear_moneda(to_decimal(row[1]))

        if monto > saldo_actual:
            cur.close()
            conn.close()
            return "El abono no puede superar el saldo pendiente", 400

        nuevo_saldo = redondear_moneda(saldo_actual - monto)
        nuevo_pagado = redondear_moneda(pagado_actual + monto)
        nuevo_estado = "pagada" if nuevo_saldo == Decimal("0.00") else "pendiente"

        cur.execute(
            """
            INSERT INTO abonos (venta_id, monto, nota)
            VALUES (%s, %s, %s)
            RETURNING id;
            """,
            (venta_id, monto, nota),
        )
        abono_id = cur.fetchone()[0]

        cur.execute(
            """
            UPDATE ventas
            SET monto_pagado = %s,
                saldo_pendiente = %s,
                estado = %s
            WHERE id = %s;
            """,
            (nuevo_pagado, nuevo_saldo, nuevo_estado, venta_id),
        )

        if metodo == "efectivo":
            cur.execute(
                """
                INSERT INTO movimientos_caja (tipo, motivo, metodo, monto, concepto, venta_id, abono_id)
                VALUES ('entrada', 'abono', 'efectivo', %s, %s, %s, %s);
                """,
                (monto, f"Abono #{abono_id} a venta #{venta_id}", venta_id, abono_id),
            )

        conn.commit()
        cur.close()
        conn.close()
        return redirect(url_for("movil_abonos"))

    cur.execute(
        """
        SELECT
            v.id,
            COALESCE(c.nombre, 'Cliente sin registrar'),
            v.total,
            v.monto_pagado,
            v.saldo_pendiente,
            v.fecha
        FROM ventas v
        LEFT JOIN clientes c ON c.id = v.cliente_id
        WHERE v.saldo_pendiente > 0
        ORDER BY v.id DESC;
        """
    )
    deudas = cur.fetchall()

    cur.execute(
        """
        SELECT
            a.id,
            a.venta_id,
            COALESCE(c.nombre, 'Cliente sin registrar'),
            a.monto,
            a.nota,
            a.fecha
        FROM abonos a
        JOIN ventas v ON v.id = a.venta_id
        LEFT JOIN clientes c ON c.id = v.cliente_id
        ORDER BY a.id DESC
        LIMIT 15;
        """
    )
    historial_abonos = cur.fetchall()

    cur.close()
    conn.close()

    return render_template(
        "movil_abonos.html",
        deudas=deudas,
        historial_abonos=historial_abonos,
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)