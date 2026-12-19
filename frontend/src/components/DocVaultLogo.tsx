interface Props {
  className?: string;
}

export function DocVaultLogo({ className = 'h-8 w-8 shrink-0' }: Props) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 64 64"
      className={className}
      aria-label="DocVault logo"
      role="img"
    >
      <defs>
        <linearGradient id="dvBg" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stopColor="#1d4ed8" />
          <stop offset="100%" stopColor="#2563eb" />
        </linearGradient>
      </defs>
      <rect width="64" height="64" rx="14" fill="url(#dvBg)" />
      <path
        d="M10 17a3 3 0 0 1 3-3h12l4 5h22a3 3 0 0 1 3 3v24a4 4 0 0 1-4 4H14a4 4 0 0 1-4-4V17z"
        fill="#93c5fd"
      />
      <rect x="17" y="13" width="28" height="14" rx="2" fill="#eff6ff" />
      <rect x="10" y="21" width="44" height="29" rx="4" fill="#ffffff" />
      <path
        fill="#1d4ed8"
        fillRule="evenodd"
        d="M14.5 27h3.6a5.4 6.5 0 0 1 0 13h-3.6V27zm2.3 2.1v8.8h1.3a3 4.4 0 0 0 0-8.8h-1.3z"
      />
      <path fill="#1d4ed8" d="M25.2 27h2.5l2.1 9.2L32 27h2.5l-3.4 13h-2.5l-3.4-13z" />
      <rect x="14.5" y="42.8" width="18" height="2.8" rx="1.4" fill="#60a5fa" />
      <circle cx="47" cy="46" r="10.5" fill="#1e3a8a" stroke="#ffffff" strokeWidth="2.2" />
      <path
        d="M43.8 45v-2a3.2 3.2 0 0 1 6.4 0v2"
        fill="none"
        stroke="#ffffff"
        strokeWidth="2"
        strokeLinecap="round"
      />
      <rect x="42.2" y="45" width="9.6" height="6.8" rx="1.6" fill="#ffffff" />
      <circle cx="47" cy="48.3" r="1.2" fill="#1e3a8a" />
    </svg>
  );
}
