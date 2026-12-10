(ns aps.gherkin
  (:require [aps.json :as aps-json]
            [clojure.string :as str]))

(def parameter-re #"<([A-Za-z0-9_]+)>")

(defn- parameters [text]
  (mapv second (re-seq parameter-re text)))

(defn- parse-step [line]
  (let [[keyword text] (str/split line #" " 2)]
    (cond-> (array-map :keyword keyword
                       :text (str/trim (or text "")))
      (seq (parameters (str/trim (or text ""))))
      (assoc :parameters (parameters (str/trim (or text "")))))))

(defn- parse-tags [line line-no]
  (mapv (fn [token]
          (if (and (str/starts-with? token "@") (> (count token) 1))
            (subs token 1)
            (throw (ex-info (format "line %d: malformed tag %s (tags are whitespace-separated names after '@')"
                                    line-no (pr-str token)) {}))))
        (remove str/blank? (str/split line #"\s+"))))

(defn- refuse-tags [pending-line what]
  (throw (ex-info (format "line %d: tag cannot precede %s" pending-line what) {})))

(defn- unattached-tag [pending-line]
  (throw (ex-info (format "line %d: tag is not followed by a feature or scenario"
                          pending-line) {})))

(defn- tag-line? [line]
  (str/starts-with? line "@"))

(defn- step? [line]
  (some #(str/starts-with? line %) ["Given " "When " "Then " "And "]))

(defn- parse-table-row [line]
  (->> (-> line str/trim (str/replace #"^\|" "") (str/replace #"\|$" ""))
       (#(str/split % #"\|"))
       (mapv str/trim)))

(defn parse-string [source]
  (loop [lines (map-indexed vector (str/split-lines source))
         feature (array-map :name "" :scenarios [])
         current nil
         section :none
         headers nil
         pending-tags []
         pending-line 0]
    (if-let [[line-index raw] (first lines)]
      (let [line-no (inc line-index)
            line (str/trim raw)
            attach (fn [value] (cond-> value (seq pending-tags) (assoc :tags pending-tags)))]
        (cond
          (or (str/blank? line) (str/starts-with? line "#"))
          (recur (rest lines) feature current section headers pending-tags pending-line)

          (tag-line? line)
          (recur (rest lines) feature current section headers
                 (into pending-tags (parse-tags line line-no))
                 (if (zero? pending-line) line-no pending-line))

          (str/starts-with? line "Feature:")
          (let [declared? (not (str/blank? (:name feature)))]
            (when (and declared? (seq pending-tags))
              (refuse-tags pending-line "a second feature declaration"))
            (recur (rest lines)
                   (attach (assoc feature :name (str/trim (subs line (count "Feature:")))))
                   nil :none nil [] 0))

          (= line "Background:")
          (do
            (when (seq pending-tags) (refuse-tags pending-line "Background:"))
            (recur (rest lines) feature nil :background nil pending-tags pending-line))

          (str/starts-with? line "Scenario Outline:")
          (let [scenario (attach (array-map :name (str/trim (subs line (count "Scenario Outline:")))
                                            :steps []
                                            :examples []))
                idx (count (:scenarios feature))]
            (recur (rest lines)
                   (update feature :scenarios conj scenario)
                   idx :scenario nil [] 0))

          (str/starts-with? line "Scenario:")
          (let [scenario (attach (array-map :name (str/trim (subs line (count "Scenario:")))
                                            :steps []
                                            :examples []))
                idx (count (:scenarios feature))]
            (recur (rest lines)
                   (update feature :scenarios conj scenario)
                   idx :scenario nil [] 0))

          (= line "Examples:")
          (do
            (when (seq pending-tags) (refuse-tags pending-line "Examples:"))
            (if (nil? current)
              (throw (ex-info (format "line %d: examples outside scenario" line-no) {}))
              (recur (rest lines) feature current :examples nil pending-tags pending-line)))

          (str/starts-with? line "|")
          (do
            (when (seq pending-tags) (refuse-tags pending-line "an examples table row"))
            (if (or (not= section :examples) (nil? current))
              (recur (rest lines) feature current section headers pending-tags pending-line)
              (let [cells (parse-table-row line)]
                (if (nil? headers)
                  (recur (rest lines) feature current section cells pending-tags pending-line)
                  (do
                    (when (not= (count cells) (count headers))
                      (throw (ex-info (format "line %d: example row has %d cells, header has %d"
                                              line-no (count cells) (count headers)) {})))
                    (recur (rest lines)
                           (update-in feature [:scenarios current :examples]
                                      conj (into (array-map) (map vector headers cells)))
                           current section headers pending-tags pending-line))))))

          (step? line)
          (do
            (when (seq pending-tags) (refuse-tags pending-line "a step"))
            (let [step (parse-step line)]
              (case section
                :background
                (recur (rest lines) (update feature :background (fnil conj []) step) current section headers pending-tags pending-line)

                (:scenario :examples)
                (if (nil? current)
                  (throw (ex-info (format "line %d: step outside scenario" line-no) {}))
                  (recur (rest lines)
                         (update-in feature [:scenarios current :steps] conj step)
                         current :scenario headers pending-tags pending-line))

                (throw (ex-info (format "line %d: step outside background or scenario" line-no) {})))))

          :else
          (if (seq pending-tags)
            (unattached-tag pending-line)
            (recur (rest lines) feature current section headers pending-tags pending-line))))
      (do
        (when (seq pending-tags)
          (unattached-tag pending-line))
        (when (str/blank? (:name feature))
          (throw (ex-info "missing feature declaration" {})))
        feature))))

(defn parse-file [path]
  (parse-string (slurp path)))

(defn write-json! [path feature]
  (aps-json/write-pretty-file! path (aps-json/strip-empty-keys #{:background :parameters :tags} feature)))
