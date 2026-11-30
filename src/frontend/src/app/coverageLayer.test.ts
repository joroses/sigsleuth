import { describe, expect, it } from "vitest";

import type { CoverageHeardNode, MapNode } from "./api";
import {
  buildCoverageLines,
  buildQuietFeatureCollection,
  cellBounds,
  cellsInView,
  coverageCellsUrl,
  coverageNodesUrl,
  nextCoverageArea,
  viewSpreadingFactor,
} from "./coverageLayer";
import { relayNodeTitle } from "./nodeDisplay";

const heard = (
  node_id: number,
  how: CoverageHeardNode["how"],
): CoverageHeardNode => ({
  node_id,
  long_name: null,
  short_name: null,
  how,
  measurements: 1,
  average_snr: 10,
  average_margin: null,
  channel: null,
});

describe("coverage cells", () => {
  it("draws the fine cell the server put a position in, about 230 m across", () => {
    // The backend's cell for 41.91974 N, 1.569995 E.
    const [west, south, east, north] = cellBounds({
      level: 17,
      x: 66107,
      y: 48695,
    });
    expect(west).toBeLessThan(1.569995);
    expect(east).toBeGreaterThan(1.569995);
    expect(south).toBeLessThan(41.91974);
    expect(north).toBeGreaterThan(41.91974);
    const widthM = (east - west) * 111_320 * Math.cos((41.92 * Math.PI) / 180);
    expect(widthM).toBeGreaterThan(220);
    expect(widthM).toBeLessThan(235);
  });

  it("draws quiet squares at their own level, whatever the cells' level", () => {
    // The zoom-15 square holding the fine cell above.
    const quiet = buildQuietFeatureCollection({
      level: 17,
      truncated: false,
      cells: [],
      quiet_level: 15,
      quiet: [{ x: 66107 >> 2, y: 48695 >> 2 }],
    });
    const [ring] = quiet.features[0].geometry.coordinates;
    const [[west, south], , [east, north]] = ring;
    expect(west).toBeLessThan(1.569995);
    expect(east).toBeGreaterThan(1.569995);
    expect(south).toBeLessThan(41.91974);
    expect(north).toBeGreaterThan(41.91974);
    const widthM = (east - west) * 111_320 * Math.cos((41.92 * Math.PI) / 180);
    expect(widthM).toBeCloseTo(910, -1);
  });

  it("asks for the nodes heard in the exact view on the map's channel", () => {
    const view = { west: -181, south: 40, east: 2.123456, north: 41, zoom: 8 };
    expect(coverageNodesUrl(view, "LongFast")).toBe(
      "/api/v1/coverage/nodes?west=-180.0000&south=40.0000&east=2.1235&north=41.0000&channel=LongFast",
    );
    expect(coverageNodesUrl(view, null)).toBe(
      "/api/v1/coverage/nodes?west=-180.0000&south=40.0000&east=2.1235&north=41.0000",
    );
  });

  it("asks for cells at the whole zoom it refetches on", () => {
    const view = { west: 0, south: 40, east: 2, north: 41, zoom: 8.96 };
    const url = new URL(coverageCellsUrl(view, null, null), "http://x");
    expect(url.searchParams.get("zoom")).toBe("8");
  });

  it("asks again only when the map leaves the area fetched or its level", () => {
    const view = { west: 0, south: 40, east: 2, north: 41, zoom: 8.2 };
    const area = nextCoverageArea(null, view);
    expect(area.fetched).toEqual({
      west: -1,
      south: 39.5,
      east: 3,
      north: 41.5,
      zoom: 8.2,
    });
    const panned = {
      west: 0.8,
      south: 40.3,
      east: 2.8,
      north: 41.3,
      zoom: 8.7,
    };
    const moved = nextCoverageArea(area, panned);
    expect(moved.fetched).toBe(area.fetched);
    expect(moved.view).toBe(panned);
    expect(nextCoverageArea(area, { ...panned, zoom: 9 }).fetched).not.toBe(
      area.fetched,
    );
    const outside = { ...panned, west: 1.5, east: 3.5 };
    expect(nextCoverageArea(area, outside).fetched.east).toBe(4.5);
  });

  it("counts only the cells in view", () => {
    const cell = (x: number) => ({
      x,
      y: 48695,
      measurements: 1,
      average_margin: null,
      average_snr: null,
      spreading_factor: 7,
      nodes: 1,
    });
    // Cell 66107 holds 1.569995 E; 66200 is about 25 km east of it.
    const list = {
      level: 17,
      truncated: false,
      cells: [cell(66107), cell(66200)],
      quiet_level: 15,
      quiet: [],
    };
    const view = {
      west: 1.56,
      south: 41.9,
      east: 1.58,
      north: 41.94,
      zoom: 15,
    };
    expect(cellsInView(list, view).cells.map((c) => c.x)).toEqual([66107]);
  });

  it("finds the view's spreading factor only when every cell shares it", () => {
    const cell = (x: number, spreading_factor: number | null) => ({
      x,
      y: 48695,
      measurements: 1,
      average_margin: 10,
      average_snr: 2.5,
      spreading_factor,
      nodes: 1,
    });
    expect(viewSpreadingFactor([cell(1, 7), cell(2, 7)])).toBe(7);
    expect(viewSpreadingFactor([cell(1, 7), cell(2, 11)])).toBeNull();
    expect(viewSpreadingFactor([cell(1, 7), cell(2, null)])).toBeNull();
    expect(viewSpreadingFactor([])).toBeNull();
  });

  it("draws solid lines to certain nodes, dashed to guesses, none to undrawn nodes", () => {
    const drawn = new Map(
      [1, 2].map((node_id) => [
        node_id,
        { node_id, latitude: 42, longitude: node_id } as MapNode,
      ]),
    );
    const lines = buildCoverageLines(
      [1.5, 41.9],
      [heard(1, "direct"), heard(2, "survey_link"), heard(9, "direct")],
      drawn,
    );
    expect(
      lines.features.map((line) => [
        line.properties.nodeId,
        line.properties.certain,
      ]),
    ).toEqual([
      [1, true],
      [2, false],
    ]);
  });
});

describe("relay byte tooltips", () => {
  it("give a node ending in 00 the ff byte it sends", () => {
    expect(
      relayNodeTitle({
        node_id: 0x0b0b0b00,
        candidates: 1,
        how: "heard_directly",
      }),
    ).toBe("Heard directly: the only node ending in ff this gateway hears");
    expect(
      relayNodeTitle({
        node_id: 0x0b0b0b1a,
        candidates: 1,
        how: "heard_directly",
      }),
    ).toBe("Heard directly: the only node ending in 1a this gateway hears");
  });
});
