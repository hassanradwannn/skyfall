import "@fontsource/montserrat/500.css";
import "@fontsource/montserrat/600.css";
import "@fontsource/montserrat/700.css";
import React from "react";
import ReactDOM from "react-dom/client";
import { BarApp } from "./BarApp";
import "./bar.css";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <BarApp />
  </React.StrictMode>,
);
