import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DiskStorageDetails } from "@/components/monitoring/DiskStorageDetails";
import { VolumeName, type DiskUsage } from "@/lib/monitoring.types";

const usage: DiskUsage = {
  volumes: [{ name: VolumeName.KNOWLEDGE, size_bytes: 1024 }],
  measured_at: null,
  database_bytes: 2048,
  free_bytes: 4096,
  total_bytes: 8192,
};

describe("DiskStorageDetails", () => {
  it("показывает базу знаний и категории Docker с закрытым списком volumes", () => {
    const { container } = render(<DiskStorageDetails usage={{ ...usage, docker: {
      image_layers_bytes: 1024,
      build_cache_bytes: 2048,
      unused_unshared_cache_bytes: 0,
      volumes_bytes: 4096,
      containers_writable_bytes: 1024,
      volumes: [{ name: "tracker_postgres_data", size_bytes: 4096 }],
    } }} />);
    expect(screen.getByText("База знаний")).toBeInTheDocument();
    expect(screen.getByText("Docker: записываемые слои контейнеров")).toBeInTheDocument();
    expect(screen.getByText("Docker: данные volumes")).toBeInTheDocument();
    expect(screen.getByText("tracker_postgres_data")).toBeInTheDocument();
    expect(container.querySelector("details")).not.toHaveAttribute("open");
    expect(screen.getByText(/размеры нельзя складывать/)).toBeInTheDocument();
    expect(screen.getByText(/журналы Docker и системы/)).toBeInTheDocument();
  });

  it.each([null, {
    image_layers_bytes: null, build_cache_bytes: 0, unused_unshared_cache_bytes: 0,
  }])("поддерживает недоступный и прежний замер: %j", (docker) => {
    const { container } = render(<DiskStorageDetails usage={{ ...usage, docker }} />);
    expect(screen.getByText("База знаний")).toBeInTheDocument();
    expect(container.querySelector("details")).toBeNull();
    if (docker) {
      expect(screen.getByText("Docker: данные volumes").nextElementSibling).toHaveTextContent("—");
    }
  });
});

it("ограничивает список крупнейшими volumes", () => {
  const volumes = Array.from({ length: 25 }, (_, index) => ({
    name: `volume-${index}`, size_bytes: 1000 - index,
  }));
  render(<DiskStorageDetails usage={{ ...usage, docker: {
    image_layers_bytes: 0, build_cache_bytes: 0, unused_unshared_cache_bytes: 0,
    volumes_bytes: 25000, containers_writable_bytes: 0, volumes,
  } }} />);
  expect(screen.getByText("volume-19")).toBeInTheDocument();
  expect(screen.queryByText("volume-20")).not.toBeInTheDocument();
  expect(screen.getByText(/20 крупнейших из 25/)).toBeInTheDocument();
});
