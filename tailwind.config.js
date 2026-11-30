/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./app/templates/**/*.html",
    "./app/**/*.py",
    "./app/static/js/**/*.js",
  ],
  darkMode: "class",
  theme: {
    extend: {
      colors: {
        // warm "reptile" accent palette
        scale: {
          50: "#f3f7f0",
          100: "#e1ecda",
          200: "#c5dbb7",
          300: "#9fc48b",
          400: "#7cab64",
          500: "#5f8f46",
          600: "#4a7235",
          700: "#3b592c",
          800: "#314826",
          900: "#2a3c21",
          950: "#151f0f",
        },
        clay: {
          50: "#fbf7f0",
          400: "#c9a06a",
          600: "#a97a3f",
          800: "#6f4d24",
        },
      },
      fontFamily: {
        sans: ["Inter", "system-ui", "-apple-system", "Segoe UI", "Roboto", "sans-serif"],
      },
    },
  },
  plugins: [],
};
