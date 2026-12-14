# Brand Kit ACQUA NOVA 💧

> Marca de agua purificada 300 LPH – Lima Norte

---

## 1. Identidad Visual

### Logo
```
        ████
    ████████████
  ████████████████
████████████████████
  ████████████████
    ████████████
        ████
        ████
  ACQUA NOVA
  AGUA PURIFICADA
```

*En proyecto web: Reemplazar con logotipo vectorial en formato PNG/SVG con fondo transparente.*

---

## 2. Paleta de Colores (Hex, RGB, CMYK)

| Color          | Uso                                      |
|----------------|------------------------------------------|
| `#1E3A5F`      | Azul Profundo – Títulos, encabezados     |
| `#0EA5E9`      | Azul Claro – Accentos, enlaces           |
| `#A7F3D0`      | Verde Agua – Botones, sellos positivos  |
| `#F0FDF4`      | Fondo Claro – Área de contenido          |
| `#1E293B`      | Texto Principal – Legibilidad            |
| `#94A3B8`      | Texto Secundario – Descripciones         |

---

## 3. Tipografía

| Nombre           | Fuente Web Safe | Google Fonts   | Uso                    |
|------------------|-----------------|----------------|------------------------|
| Titulares        | `Inter Bold`    | Roboto / Inter | H1, H2                 |
| Subtitulares     | `Inter SemiBold`| Roboto / Inter | H3, H4                 |
| Cuerpo/Contenido | `Inter Regular` | Roboto / Inter | P, LI, SPAN            |
| Acciones         | `Inter Medium`  | N/A (CSS)      | Botones, etiquetas     |

```css
/* Fuente recomendada */
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');

body { font-family: 'Inter', sans-serif; }
```

---

## 4. Elementos de Comunicación

### Lema / Tagline
> **ACQUA NOVA – Tu Agua, Nuestra Calidad, Tu Futuro Limpio.**

### Mensaje Institucional
ACQUA NOVA es una planta purificadora de agua con capacidad de tratamiento de 300 litros por hora (LPH). Fundada con la misión de ofrecer agua purificada de absoluta calidad a la comunidad de Lima Norte, nos certificamos bajo los estándares de DIGESA y operamos con la más alta exigencia de higiene y trazabilidad sanitaria.

### Voces
- **Profesional:** “Contamos con certificados vigentes y un proceso de tratamiento bajo control.”
- **Cercana:** “Tu bienestar es nuestraprioridad; queremos ser tu marca de confianza.”
- **Social:** “Gracias a nuestra Red de Clientes, entregamos agua sana a hogares y negocios.”

---

## 5. Estructura de Página Web sugerida

```
/home
├── Hero (¿Para qué sirve ACQUA NOVA?)
├── Beneficios (Salud, Ahorro, Sostenibilidad)
├── ¿Cómo funciona? (Proceso: Agua Cruda → Ozono → Permeabilidad)
├── Testimonios / Clientes Fijos
│
/products
│   ├── Bidón 20L Solo Recarga
│   ├── Botella 10L Premium
│   └── Botellón 20L Económico
│
/radar
│   └── Calculadora de reposición (predicción de necesidad)
│
/contact
│   ├── Zona (Google Maps integrado)
│   └── WhatsApp (botón flotante)
│
/terms   – Términos y condiciones
/privacy  – Política de privacidad
```

---

## 6. Componentes UI

### Botón Primario (Azul)
```html
<button class="bg-[#0EA5E9] hover:bg-[#1E3A5F] text-white font-semibold py-3 px-6 rounded-lg transition-colors">
  Solicita tu pedido vía WhatsApp
</button>
```

### Botón Secundario (Verde)
```html
<button class="bg-[#A7F3D0] hover:bg-[#8FBC8D] text-[#1E293B] font-semibold py-3 px-6 rounded-lg transition-colors">
  Obtén tu descuento por referidos
</button>
```

### Tarjeta de Producto
```html
<div class="border border-gray-200 rounded-xl p-6 shadow-sm hover:shadow-md transition-shadow">
  <h3 class="text-xl font-bold mb-2">Bidón 20L Solo Recarga</h3>
  <p class="text-gray-600 text-sm mb-4">Agua purificada con ozono – Retorna tu envase y ahorra S/ X.XX</p>
  <div class="flex space-x-2">
    <a href="https://wa.me/51..." class="bg-[#0EA5E9] text-white text-center py-2 px-4 rounded hover:bg-[#1E3A5F]">
      Pedir
    </a>
    <button class="text-[#0EA5E9] hover:underline">Ver detalle</button>
  </div>
</div>
```

---

## 7. Mensajes Clave para Comunicación Digital

| Tema                   | Mensaje breve                                      |
|------------------------|----------------------------------------------------|
| Agua segura            | Agua purificada con ozono: libre de bacterias, cloro residual y minerales. |
| Ahorro mensual         | 50% menos que botellas compradas individualmente. |
| Trazabilidad           | Cada lote tiene código único y fecha de vencimiento. |
| Beneficio ecológico    | Reutilizamos envases: 1 árbol plantado por cada 100 envases devueltos. |

---

## 8. Hashtags y Palabras Clave para Redes

```
#ACQUANOVA #AguaPurificada #Limonar #LimaNorte #BidonReutilizable #AguaSinCloro #SaludConAgua
```

---

> **Fin del Brand Kit** – Listo para usar en cualquier proyecto web estático o dinámico.
> 
> 🤖 Generado con [Claude Code](https://claude.com/claude-code)