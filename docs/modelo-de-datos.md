# Modelo de datos

Este documento describe el modelo de datos **tal como está implementado** en este repositorio. Reemplaza al modelo
entregado al inicio del proyecto, que tenía una tabla de carrito y no tenía procedimientos de fabricación.

- Base de datos: PostgreSQL 16, la única base de datos del sistema (también guarda la cola de trabajos).
- Fuente de verdad del esquema: la migración de Alembic `migrations/versions/0001_initial_schema.py`. Los modelos de
  SQLAlchemy (`app/modules/*/models.py`) la reflejan, y `tests/test_migration_schema.py` comprueba que coinciden.
- 21 tablas. Todos los identificadores son UUID (`gen_random_uuid()`). Dinero y cantidades usan `NUMERIC`, nunca `float`.

## Cambios respecto al modelo anterior

### 1. Procedimientos de fabricación por producto

Para calcular el tiempo de fabricación, cada producto tiene un **procedimiento**: un conjunto de operaciones
(corte, barnizado, ensamble, empaque, transporte...) unidas por dependencias. Las dependencias forman un grafo
dirigido sin ciclos (DAG). El tiempo total se calcula con el método de la ruta crítica (CPM): la entrega es el
camino más largo del grafo, no la suma de todas las operaciones, porque las ramas paralelas avanzan al mismo tiempo.

| Tabla | Para qué sirve |
|---|---|
| `production_operations` | Una operación de un producto: tipo (`FABRICATION`, `ASSEMBLY`, `PACKAGING`, `TRANSPORTATION`), duración en días hábiles, condición opcional |
| `operation_dependencies` | "La operación B empieza cuando termina la A" (aristas del DAG) |
| `operation_materials` | Material que consume una operación y su fórmula de cantidad sobre los parámetros (`p.ancho_160 * 0.5`, `p.cajon_con * 12`, `p.arm_count * 4 + 8`) |
| `product_components` | Lista de materiales (BOM): un producto formado por otros (hoy el seed no incluye ninguno) |
| `operation_component_inputs` | Una operación espera a que un componente completo esté terminado |

Así la configuración del cliente cambia el tiempo de entrega de dos formas:

- **Operaciones condicionales.** `condition_expr` decide si la operación existe. Por ejemplo, el refuerzo de los
  brazos largos del dron solo se hace con `p.arm_length > 300`, la prueba de balance del dron solo cuando `p.arm_count >= 6`
  y la fabricación de la sombrilla solo con `not p.sombrilla_ninguna`.
- **Material.** Las fórmulas de cantidad dependen de las medidas y de las opciones elegidas. Si el pedido necesita más material del que hay en
  stock, el planificador agrega un paso de compra con el tiempo de reposición del material
  (`materials.procurement_lead_time_days`) antes de la operación que lo usa.

Cada procedimiento debe terminar en exactamente una operación de `TRANSPORTATION` precedida por un `PACKAGING`
(regla V5). El administrador edita los procedimientos desde la API de administración, que valida el grafo
(reglas V1 a V8) antes de guardar.

### 2. El carrito no se guarda en la base de datos

No existe una tabla `carts` ni `cart_items`. El flujo de compra es:

1. El cliente configura un producto (predeterminado o personalizado) y pide una **cotización** (`quotations`).
   La cotización queda guardada con su `user_id`, la configuración, el precio, el plan de producción y los materiales
   (`quotation_materials`). Esos datos son una foto fija: no cambian aunque luego cambien precios o stock.
2. El cliente recibe la cotización por correo con un enlace de confirmación (`confirmation_tokens`).
3. Al confirmar se crea el **pedido** (`orders`, uno por cotización) y se reserva el inventario
   (`inventory_reservations`). El stock solo se reserva en este paso, nunca al cotizar.

Las cotizaciones abiertas cumplen el papel de "compras pendientes" del usuario: quedan en la base de datos y el
usuario las ve al volver a entrar (`GET /api/v1/quotations`). Cada cotización tiene un solo producto, así que un
pedido también tiene un solo producto. Comprar varios productos significa hacer varias cotizaciones y pedidos.

## Diagrama entidad-relación

```mermaid
erDiagram
    users ||--o{ refresh_tokens : "sesiones"
    users ||--o{ quotations : "pide"
    users ||--o{ orders : "compra"
    users ||--o{ material_prices : "registra (created_by)"
    users ||--o{ pricing_parameters : "registra (created_by)"
    users ||--o{ admin_audit_log : "actor"

    products ||--o{ product_parameters : "parámetros configurables"
    products ||--o{ product_components : "padre (BOM)"
    products |o--o{ product_components : "componente de catálogo"
    products ||--o{ production_operations : "procedimiento"
    product_components |o--o{ production_operations : "operaciones de componente interno"

    production_operations ||--o{ operation_dependencies : "predecesora"
    production_operations ||--o{ operation_dependencies : "sucesora"
    production_operations ||--o{ operation_materials : "consume"
    production_operations ||--o{ operation_component_inputs : "espera componente"
    product_components ||--o{ operation_component_inputs : "entrada"
    materials ||--o{ operation_materials : "usado en"
    materials ||--o{ material_prices : "historial de precios"

    products ||--o{ quotations : "cotizado"
    quotations ||--o{ quotation_materials : "materiales (foto fija)"
    materials ||--o{ quotation_materials : ""
    quotations ||--o{ confirmation_tokens : "enlace de confirmación"
    quotations ||--o| orders : "se convierte en"
    orders ||--o{ inventory_reservations : "reserva"
    materials ||--o{ inventory_reservations : ""

    quotations |o--o{ jobs : "trabajos"
    orders |o--o{ jobs : "trabajos"
    quotations |o--o{ email_logs : "correos"
    orders |o--o{ email_logs : "correos"
    jobs |o--o{ email_logs : ""

    users {
        uuid id PK
        text name
        text email "único sin mayúsculas"
        text password_hash "argon2"
        text role "CUSTOMER | ADMIN"
        bool is_active
    }
    refresh_tokens {
        uuid id PK
        uuid user_id FK
        uuid family_id
        bytea token_hash "único"
        timestamptz expires_at
        timestamptz used_at
        timestamptz revoked_at
    }
    products {
        uuid id PK
        text code "único"
        text name
        text category "MUEBLE_INTERIOR | MUEBLE_EXTERIOR | CAJA_MUSICAL | CHASIS_DRON"
        text product_type "SELLABLE | COMPONENT"
        text inventor_template_id
        text inventor_template_version
        bool is_active
    }
    product_parameters {
        uuid id PK
        uuid product_id FK
        text name "único por producto"
        text display_name
        text data_type "NUMBER | INTEGER | ENUM | BOOLEAN"
        jsonb default_value
        numeric min_value
        numeric max_value
        numeric step_value
        text unit
        jsonb options
        bool is_required
    }
    product_components {
        uuid id PK
        uuid parent_product_id FK
        uuid component_product_id FK "NULL = componente interno"
        text name
        text quantity_formula
        bool is_active
    }
    production_operations {
        uuid id PK
        uuid product_id FK
        uuid product_component_id FK "opcional"
        text name
        text operation_type "FABRICATION | ASSEMBLY | PACKAGING | TRANSPORTATION"
        text duration_source "FIXED | TRANSPORT_RATE"
        numeric duration_days "NULL = desconocida"
        text condition_expr "opcional"
        int sequence_hint "solo presentación"
        bool is_active
    }
    operation_dependencies {
        uuid id PK
        uuid predecessor_operation_id FK
        uuid successor_operation_id FK
    }
    operation_materials {
        uuid id PK
        uuid operation_id FK
        uuid material_id FK
        text quantity_formula
    }
    operation_component_inputs {
        uuid id PK
        uuid operation_id FK
        uuid product_component_id FK
    }
    materials {
        uuid id PK
        text code "único"
        text name
        text unit
        numeric on_hand_quantity
        numeric reserved_quantity
        numeric procurement_lead_time_days
        bool is_active
    }
    material_prices {
        uuid id PK
        uuid material_id FK
        numeric unit_price
        char currency
        timestamptz effective_from "solo se agregan filas"
        uuid created_by FK
    }
    pricing_parameters {
        uuid id PK
        text key "labor_rate_per_day.FABRICATION, margin_percent..."
        numeric value
        timestamptz effective_from
        uuid created_by FK
    }
    transport_rates {
        uuid id PK
        char country_code
        text region_code
        numeric duration_days
        numeric price
        char currency
        bool is_active
    }
    admin_audit_log {
        uuid id PK
        uuid actor_user_id FK
        text action
        text entity_type
        text entity_id
        jsonb before_value
        jsonb after_value
    }
    quotations {
        uuid id PK
        uuid user_id FK
        uuid product_id FK
        text status "PENDING ... SENT, ACCEPTED, EXPIRED, FAILED, REQUIRES_REVIEW"
        jsonb configuration
        jsonb destination "dirección de entrega"
        jsonb production_schedule_snapshot
        jsonb pricing_snapshot
        numeric procurement_duration
        numeric fabrication_duration
        numeric assembly_duration
        numeric packaging_duration
        numeric transportation_duration
        numeric estimated_total_duration
        date estimated_delivery_date
        numeric total_price
        timestamptz expires_at
    }
    quotation_materials {
        uuid id PK
        uuid quotation_id FK
        uuid material_id FK
        numeric required_quantity
        numeric planned_stock_quantity
        numeric missing_quantity
        numeric unit_price
        numeric subtotal
    }
    confirmation_tokens {
        uuid id PK
        uuid quotation_id FK
        bytea token_hash
        timestamptz expires_at
        timestamptz used_at
        timestamptz revoked_at
    }
    orders {
        uuid id PK
        uuid quotation_id FK "único"
        uuid user_id FK
        text status "CONFIRMED | RESERVATION_FAILED | IN_PRODUCTION | COMPLETED | CANCELLED"
        timestamptz confirmed_at
    }
    inventory_reservations {
        uuid id PK
        uuid order_id FK
        uuid material_id FK
        numeric quantity
        text status "ACTIVE | RELEASED | CONSUMED | EXPIRED"
    }
    jobs {
        uuid id PK
        text job_type
        text worker_type "BACKEND | CAD"
        text status
        text idempotency_key "único"
        uuid quotation_id FK
        uuid order_id FK
        jsonb payload
        int attempts
    }
    email_logs {
        uuid id PK
        uuid quotation_id FK
        uuid order_id FK
        uuid job_id FK
        text recipient
        text message_type "QUOTATION | ORDER_CONFIRMATION"
        text delivery_mode "ATTACHMENT | DOWNLOAD_LINK"
        text status "PENDING | ACCEPTED | FAILED"
        text provider_message_id
    }
```

## Opciones ENUM en las fórmulas

Una fórmula no puede leer un parámetro ENUM como valor, pero sí cada una de sus opciones como un booleano llamado
`p.<parámetro>_<opción>`: verdadero para la opción que eligió el cliente y falso para las demás. En una cuenta, un
booleano vale 1 o 0:

| Fórmula o condición | Qué hace |
|---|---|
| `4 * p.capacidad_4 + 6 * p.capacidad_6 + 8 * p.capacidad_8` | personas de la capacidad elegida |
| `2 + 3 * (1 - p.sombrilla_ninguna)` | 3 unidades más solo si hay sombrilla |
| `not p.sombrilla_ninguna` (condición) | el paso existe solo con sombrilla |
| `p.diseno_llamas or p.diseno_mandala` (condición) | grabado detallado |

El texto de la opción se convierte en identificador así: todo carácter que no sea `A-Z a-z 0-9 _` pasa a `_`, se
conservan las mayúsculas y el nombre del parámetro va primero (por eso `"4"` da `p.capacidad_4`, `"sin-cajon"` da
`p.tipo_sin_cajon` y `"rojo claro"` da `p.color_rojo_claro`). Dos orígenes pueden dar el mismo nombre (`"a-b"` y `"a_b"`
en un parámetro; la opción `y_z` de `x` y la opción `z` de `x_y`; una opción y un parámetro booleano `capacidad_4`): el
panel de administración y el cálculo los rechazan (`ENUM_FLAG_COLLISION`), así que un nombre nunca toma el valor de otro.
Una opción que no existe (`p.sombrilla_nada`) se rechaza al guardar con el error `unknown parameter 'p.sombrilla_nada'`.
Detalle técnico en el README del backend, "ENUM options in formulas".

## Procedimientos de ejemplo (datos de prueba)

`python -m scripts.seed` con `APP_ENV=development` o `test` carga un procedimiento para cada uno de los 6 productos
vendibles. Todas las duraciones, fórmulas y materiales son **PLACEHOLDER**: sirven para probar el sistema y la empresa
debe reemplazarlos por datos reales desde el panel de administración. Fuera de esos entornos el seed solo crea el
catálogo, y los procedimientos se cargan desde la administración.

| Producto | Procedimiento (días hábiles) | Total con las opciones por defecto y transporte de 3 días |
|---|---|---|
| Escritorio de estudio con silla (`INTERIOR_DESK_3D`) | Corte de tablero y largueros (1) > [Refuerzo central, 0,5, solo 160 cm] > Acabado de la superficie (1) > Ensamble (1) > [Instalación del cajón, 0,5, solo con cajón] > Empaque (1) > Transporte, con la silla (1) y la cajonera (1,5, solo con cajón) en paralelo | 7 |
| Mesa con bancas y sombrilla (`EXTERIOR_TABLE_3D`) | [Corte de vigas (2, madera) o soldadura de tubos (3, acero)] > [Cortes a inglete (1, hexagonal)] > [Tratamiento (2, madera) o pintura anticorrosiva (1, acero)] > [Bancas adicionales (1, capacidad 8)] > Ensamble y anclaje (2) > Empaque (1) > Transporte, con la sombrilla (2, solo si hay) en paralelo | 10 |
| Caja musical (`MUSIC_BOX_3D`) | Corte y fresado (0,5 pequeña, 1 mediana, 1,5 grande) > Grabado láser (1, o 2 con `llamas` y `mandala`) > Lacado (1), en paralelo con Afinación del mecanismo (1) > Montaje (1) > Empaque (1) > Transporte | 8 |
| Chasis dron (`DRONE_CHASSIS`, `DRONE_CHASSIS_LIGHT`, `DRONE_CHASSIS_HEAVY`) | Corte CNC (1 o 2) > Refuerzo (1, brazos de más de 300 mm) > Ensamble (1) > Prueba de balance (1, 6 brazos o más) > Empaque (1) > Transporte | 6, 6 y 9 |

Ejemplos de cómo cambia el precio y el tiempo con las opciones (totales en USD con el transporte de 15 USD, datos
PLACEHOLDER; el resto de las opciones en su valor por defecto):

| Producto | Opción | Total (días hábiles) |
|---|---|---|
| Mesa con bancas y sombrilla | capacidad 4 / 6 / 8 | 328,30 (10) / 362,80 (10) / 418,90 (11) |
| | sombrilla ninguna / abierta | 262,50 (10) / 362,80 (10) |
| | forma rectangular / hexagonal | 362,80 (10) / 401,33 (11) |
| | acabado madera / acero | 362,80 (10) / 395,90 (10) |
| Caja musical | tamaño pequeño / mediano / grande | 135,98 (7,5) / 151,50 (8) / 170,94 (8,5) |
| | diseño abanico / llamas | 151,50 (8) / 171,50 (9) |
| Escritorio | ancho 120 / 140 / 160 | 200,76 (7) / 207,96 (7) / 229,96 (7,5) |
| | sin cajón / con cajón | 207,96 (7) / 275,86 (7,5) |
| | acabado roble / nogal / blanco | 207,96 (7) / 218,04 (7) / 192,84 (7) |

Cuando una configuración necesita más material del que hay en stock, el tiempo también cambia: con 1,1 m² de tablero
en stock, un escritorio de 120 cm sin cajón (1,02 m²) tarda 7 días, y uno de 160 cm con cajón (2,16 m²) necesita comprar
tablero (4 días de reposición) y tarda 12.
