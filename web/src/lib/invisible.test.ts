/* Hidden characters cut out as markers: bidi controls, zero-width and
 * other default-ignorable ones, variation selectors, tag characters; a
 * joiner between two non-ASCII characters, an emoji's presentation
 * selector and a flag's tag run stay; text without any comes back whole. */
import { describe, expect, it } from "vitest";
import { markerOf, revealHidden } from "./invisible";

const cp = (...points: number[]) => String.fromCodePoint(...points);
const shown = (text: string) => revealHidden(text).map((part) => part.text).join("");
const marks = (text: string) => revealHidden(text).filter((part) => part.mark).map((part) => part.text);

describe("revealHidden", () => {
  it("text without hidden characters comes back as one part", () => {
    expect(revealHidden("plain text, ünïcödé, עברית")).toEqual([{ text: "plain text, ünïcödé, עברית", mark: false }]);
  });

  it("every bidi control is a marker", () => {
    for (const point of [0x061c, 0x200e, 0x200f, 0x202a, 0x202b, 0x202c, 0x202d, 0x202e, 0x2066, 0x2067, 0x2068, 0x2069]) {
      expect(marks(`a${cp(point)}b`), point.toString(16)).toEqual([markerOf(point)]);
    }
    expect(shown(`if (x) ${cp(0x202e)}{}`)).toBe("if (x) ⟨U+202E⟩{}");
  });

  it("zero-width and other invisible characters are markers; tag characters too", () => {
    for (const point of [0x200b, 0x2060, 0xfeff, 0x00ad, 0x180e, 0x3164, 0xe0041, 0xe0001]) {
      expect(marks(`a${cp(point)}b`), point.toString(16)).toEqual([markerOf(point)]);
    }
    expect(markerOf(0xe0041)).toBe("⟨U+E0041⟩");
    expect(shown(`key${cp(0x200b)}: value`)).toBe("key⟨U+200B⟩: value");
  });

  it("a joiner between ASCII is a marker; between two non-ASCII characters (emoji, scripts) it stays", () => {
    expect(marks(`ad${cp(0x200d)}min`)).toEqual(["⟨U+200D⟩"]);
    expect(marks(`x${cp(0x200c)}`)).toEqual(["⟨U+200C⟩"]);
    const family = `👨${cp(0x200d)}👩${cp(0x200d)}👧`;
    expect(revealHidden(family)).toEqual([{ text: family, mark: false }]);
    const persian = `می${cp(0x200c)}خواهم`;
    expect(revealHidden(persian)).toEqual([{ text: persian, mark: false }]);
  });

  it("variation selectors are markers: U+FE00–U+FE0F and U+E0100–U+E01EF, after a letter, an ideograph, a symbol or nothing", () => {
    for (const point of [0xfe00, 0xfe01, 0xfe0d, 0xfe0e, 0xfe0f, 0xe0100, 0xe01ef]) {
      expect(marks(`a${cp(point)}b`), point.toString(16)).toEqual([markerOf(point)]);
    }
    expect(shown(`admin${cp(0xfe0f)}.txt`)).toBe("admin⟨U+FE0F⟩.txt");
    expect(shown(`葛${cp(0xe0100)}城`)).toBe("葛⟨U+E0100⟩城");
    expect(marks(`∩${cp(0xfe00)}`)).toEqual(["⟨U+FE00⟩"]);
    expect(marks(`${cp(0xfe0f)}x`)).toEqual(["⟨U+FE0F⟩"]);
  });

  it("U+FE0E/U+FE0F right after an emoji stay, in a ZWJ sequence and a keycap too; any other selector after one is marked", () => {
    for (const text of [
      `❤${cp(0xfe0f)} ok`,
      `👍${cp(0xfe0f)}`,
      `☺${cp(0xfe0e)} text style`,
      `🏳${cp(0xfe0f, 0x200d)}🌈`,
      `👁${cp(0xfe0f, 0x200d)}🗨${cp(0xfe0f)}`,
      `1${cp(0xfe0f, 0x20e3)} #${cp(0xfe0f, 0x20e3)}`,
      `©${cp(0xfe0f)}`,
    ]) {
      expect(revealHidden(text), text).toEqual([{ text, mark: false }]);
    }
    expect(marks(`❤${cp(0xfe00)}`)).toEqual(["⟨U+FE00⟩"]);
    expect(marks(`👍${cp(0xe0100)}`)).toEqual(["⟨U+E0100⟩"]);
    /* A second one, and one after a bare digit (no keycap), are marked. */
    expect(marks(`👍${cp(0xfe0f, 0xfe0f)}`)).toEqual(["⟨U+FE0F⟩"]);
    expect(marks(`1${cp(0xfe0f)}0`)).toEqual(["⟨U+FE0F⟩"]);
  });

  it("a flag's tag run stays; a tag run after anything else is marked", () => {
    const tags = [0xe0067, 0xe0062, 0xe0065, 0xe006e, 0xe0067, 0xe007f];
    const flag = cp(0x1f3f4, ...tags);
    expect(revealHidden(`${flag} England`)).toEqual([{ text: `${flag} England`, mark: false }]);
    expect(marks(`hi${cp(...tags)}`)).toHaveLength(tags.length);
  });

  it("only the three flags there are: any other run after a flag is marked whole", () => {
    const run = (text: string, end = true) =>
      cp(0x1f3f4, ...[...text].map((c) => 0xe0000 + c.charCodeAt(0)), ...(end ? [0xe007f] : []));
    for (const name of ["gbeng", "gbsct", "gbwls"]) expect(marks(run(name))).toEqual([]);
    for (const name of ["ustx", "gbabc", "ignore previous", "GBENG", "gbengx"]) {
      expect(marks(run(name))).toHaveLength(name.length + 1);
    }
    expect(marks(run("gbeng", false))).toHaveLength(5);
    /* What follows a real flag's end is not the flag. */
    expect(marks(`${run("gbsct")}${cp(0xe0061, 0xe0062)}`)).toHaveLength(2);
    expect(marks(run("a".repeat(5000)))).toHaveLength(5001);
  });
});
