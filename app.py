import os
import psycopg2
from dotenv import load_dotenv
from flask import Flask

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "clave-temporal-kamystore")


def get_db_connection():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("Falta DATABASE_URL en el archivo .env")
    return psycopg2.connect(database_url)


@app.route("/")
def inicio():
    return "KamyStore listo"


@app.route("/test-db")
def test_db():
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT version();")
        version = cur.fetchone()[0]
        cur.close()
        conn.close()
        return f"Conectado a PostgreSQL: {version}"
    except Exception as exc:
        return f"Error de conexión: {exc}", 500


if __name__ == "__main__":
    app.run(debug=True)