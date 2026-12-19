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
      <path d="M17 12h20l11 11v27a3 3 0 0 1-3 3H17a3 3 0 0 1-3-3V15a3 3 0 0 1 3-3z" fill="#ffffff" />
      <path d="M37 12v9a2 2 0 0 0 2 2h9z" fill="#dbeafe" />
      <path d="M37 12v9a2 2 0 0 0 2 2h9" fill="none" stroke="#93c5fd" strokeWidth="1.5" strokeLinejoin="round" />
      <path
        fill="#1d4ed8"
        fillRule="evenodd"
        d="M19.5 25h4.3a6.2 7.5 0 0 1 0 15h-4.3V25zm2.7 2.4v10.2h1.6a3.4 5.1 0 0 0 0-10.2h-1.6z"
      />
      <path fill="#1d4ed8" d="M32 25h2.9l2.6 10.8L40.1 25H43l-4 15h-3L32 25z" />
      <rect x="19.5" y="44.5" width="23" height="3.2" rx="1.6" fill="#60a5fa" />
    </svg>
  );
}
