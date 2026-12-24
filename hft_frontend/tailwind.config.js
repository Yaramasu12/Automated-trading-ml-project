/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        gray: {
          100: '#192b21', 200: '#283a30', 300: '#35473c', 400: '#4a594f',
          500: '#5e6a61', 600: '#6c776e', 700: '#bbc4b9', 800: '#e1e5dc',
          900: '#f7f8f4', 950: '#fffefb',
        },
        surface: {
          DEFAULT: '#f2f4ed',   // app background (deepened for more card contrast)
          card: '#fffffd',      // default card
          elevated: '#e9eee4',  // raised card / hover
          inset: '#f7f8f3',     // wells, chart backdrops, code
          border: '#dce2d7',    // hairline
          'border-strong': '#a9b5a8',
        },
        brand: {
          green: '#11643f',
          'green-dim': '#238636',
          red: '#b32938',
          'red-dim': '#da3633',
          gold: '#205d3e',
          yellow: '#815808',
          purple: '#873868',
          peach: '#99522b',
          orange: '#93400b',
        },
        // Semantic status ramp (state, never reused as a categorical series hue).
        status: {
          good: '#11643f',
          warn: '#815808',
          serious: '#93400b',
          critical: '#b32938',
          neutral: '#616f64',
        },
        ink: {
          DEFAULT: '#172c20',   // primary text
          muted: '#4f6056',     // secondary text
          faint: '#657369',     // tertiary / labels
        },
      },
      fontFamily: {
        mono: ['JetBrains Mono', 'Fira Code', 'ui-monospace', 'Consolas', 'monospace'],
        sans: ['Inter', 'ui-sans-serif', 'system-ui', '-apple-system', 'Segoe UI', 'sans-serif'],
      },
      boxShadow: {
        card: '0 3px 10px #233a2407, 0 1px 2px #233a2408',
        'card-hover': '0 4px 16px -2px rgba(26,57,37,0.12)',
        pop: '0 8px 32px -8px rgba(26,57,37,0.18)',
      },
      borderRadius: {
        xl: '0.75rem',
      },
      animation: {
        'pulse-slow': 'pulse 3s cubic-bezier(0.4, 0, 0.6, 1) infinite',
        'fade-in': 'fadeIn 0.25s ease-out',
        'ping-slow': 'ping 2.5s cubic-bezier(0, 0, 0.2, 1) infinite',
        shimmer: 'shimmer 1.4s ease-in-out infinite',
      },
      keyframes: {
        fadeIn: {
          '0%': { opacity: '0', transform: 'translateY(4px)' },
          '100%': { opacity: '1', transform: 'translateY(0)' },
        },
        shimmer: {
          '0%, 100%': { opacity: '0.35' },
          '50%': { opacity: '0.7' },
        },
      },
    },
  },
  plugins: [],
}
