const paths = {
  db: "M4 6C4 1 20 1 20 6S4 11 4 6ZM4 6v12c0 5 16 5 16 0V6M4 12c0 5 16 5 16 0",
  model: "M12 2 3 7v10l9 5 9-5V7L12 2ZM3 7l9 5 9-5M12 12v10M7.5 4.5l9 5",
  panel:
    "M5 3.5h14a2 2 0 0 1 2 2v13a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-13a2 2 0 0 1 2-2ZM9 4v16",
  next: "m9 6 6 6-6 6",
  back: "m15 6-6 6 6 6",
  down: "m6 9 6 6 6-6",
  arrow: "M4 12h16m-6-6 6 6-6 6",
  add: "M5 12h14M12 5v14",
  new: "M12 4H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h13a2 2 0 0 0 2-2v-7M9 15l.8-3.8L18.5 2.5a2.1 2.1 0 0 1 3 3l-8.7 8.7L9 15Z",
  search: "M17.5 10.5a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 5.5 5.5",
  chat: "M21 11.5a9 9 0 0 1-9 9 9 9 0 0 1-4.4-1L3 21l1.4-4.8A9 9 0 1 1 21 11.5Z",
  close: "M6 6l12 12M18 6 6 18",
  reload:
    "M20 11a8.2 8.2 0 0 0-14.6-4L3 10m0-6v6h6m-5 3a8.2 8.2 0 0 0 14.6 4l2.4-3m0 6v-6h-6",
  send: "M12 20V4M5 11l7-7 7 7",
  monitor: "M5 4h14q2 0 2 2v10q0 2-2 2H5q-2 0-2-2V6q0-2 2-2ZM9 21h6M12 18v3",
  console:
    "M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Zm2 5 3 3-3 3m6 0h4",
  spark:
    "m10 4 2.4 6.6L19 13l-6.6 2.4L10 22l-2.4-6.6L1 13l6.6-2.4L10 4ZM19 2v6m-3-3h6",
  folder:
    "M3 17V6q0-2 2-2h5l2 3h7q2 0 2 2v2M3 18l2-7h17l-2 7q-.5 2-2 2H5q-2 0-2-2Z",
  check: "m5 12 5 5L20 7",
  trash: "M3 6h18M10 10v7m4-7v7M8 6V3h8v3M5 6l1 14q.1 1 2 1h8q1.9 0 2-1l1-14",
};
export function Icon({
  name,
  size = 16,
}: {
  name: keyof typeof paths;
  size?: number;
}) {
  return (
    <svg
      aria-hidden="true"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d={paths[name]} />
    </svg>
  );
}
