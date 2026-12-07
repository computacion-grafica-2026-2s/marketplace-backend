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
| `operation_materials` | Material que consume una operación y su fórmula de cantidad sobre los parámetros (`p.table_width * 0.0015`) |
| `product_components` | Lista de materiales (BOM): un producto formado por otros (el estudio interior lleva mesa y silla) |
| `operation_component_inputs` | Una operación espera a que un componente completo esté terminado |

Así la configuración del cliente cambia el tiempo de entrega de dos formas:

- **Operaciones condicionales.** `condition_expr` decide si la operación existe. Por ejemplo, el grabado láser de la
  caja musical solo se hace con `p.engraving`, y la prueba de balance del dron solo cuando `p.arm_count >= 6`.
- **Material.** Las fórmulas de cantidad dependen de las medidas. Si el pedido necesita más material del que hay en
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

## Procedimientos de ejemplo (datos de prueba)

`python -m scripts.seed` con `APP_ENV=development` o `test` carga un procedimiento para cada uno de los 12 productos
vendibles. Todas las duraciones, fórmulas y materiales son **PLACEHOLDER**: sirven para probar el sistema y la empresa
debe reemplazarlos por datos reales desde el panel de administración. Fuera de esos entornos el seed solo crea el
catálogo, y los procedimientos se cargan desde la administración.

| Categoría | Procedimiento (días hábiles) | Total con transporte de 3 días |
|---|---|---|
| Mueble interior (`INTERIOR_STUDY`) | Mesa (5) y silla (3, más 2 de compra si no hay madera) en paralelo > Ensamble (1) > Empaque (1) > Transporte | 10 |
| Mueble interior (`INTERIOR_COMPACT`, `INTERIOR_WIDE`) | Corte de tableros (1 o 2) > Lijado y barnizado (1) > Ensamble (1) > Empaque (1) > Transporte | 7 y 8 |
| Mueble exterior (`EXTERIOR_STUDY`, `EXTERIOR_PERGOLA`, `EXTERIOR_GAZEBO`) | Corte de vigas (2 o 3) > Tratamiento para intemperie (2), en paralelo con Fabricación del techo (2) > Ensamble y anclaje (2 o 3) > Empaque (1) > Transporte | 10, 10 y 12 |
| Caja musical (`MUSIC_BOX_SMALL`, `MUSIC_BOX`, `MUSIC_BOX_LARGE`) | Corte y fresado (1) > Grabado láser (1, solo con grabado) > Lacado (1), en paralelo con Afinación del mecanismo (1) > Montaje (1) > Empaque (1) > Transporte | 7, o 8 con grabado |
| Chasis dron (`DRONE_CHASSIS`, `DRONE_CHASSIS_LIGHT`, `DRONE_CHASSIS_HEAVY`) | Corte CNC (1 o 2) > Refuerzo (1, brazos de más de 300 mm) > Ensamble (1) > Prueba de balance (1, 6 brazos o más) > Empaque (1) > Transporte | 6, 6 y 9 |

Ejemplo de cómo cambia el tiempo con las medidas: con 2 m² de tablero en stock, una mesa amplia de 1000 mm
(1,5 m²) tarda 8 días; una de 2000 mm (3 m²) necesita comprar tablero (4 días de reposición) y tarda 12.
