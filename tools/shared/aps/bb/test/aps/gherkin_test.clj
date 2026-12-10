(ns aps.gherkin-test
  (:require [aps.json :as aps-json]
            [aps.gherkin :as gherkin]
            [clojure.test :refer [deftest is testing]]))

(def sample-feature
  "
Feature: Withdrawals

Background:
  Given an account balance of <balance>

Scenario Outline: Withdraw cash
  When the customer withdraws <amount>
  Then the remaining balance is <remaining>

Examples:
  | balance | amount | remaining |
  | 100     | 20     | 80        |
  | 50      | 5     | 45        |
")

(def plain-feature
  "Feature: plain
  Scenario: plain scenario
    Given a step
")

(def tagged-feature
  "@real_timer @soak
Feature: tagged feature
  @fast
  Scenario: tagged scenario
    Given a step
  @slow @fast
  Scenario Outline: tagged outline
    Given a step for <name>

  Examples:
    | name |
    | one  |
")

(def plain-json
  (str "{\n"
       "  \"name\" : \"plain\",\n"
       "  \"scenarios\" : [ {\n"
       "    \"name\" : \"plain scenario\",\n"
       "    \"steps\" : [ {\n"
       "      \"keyword\" : \"Given\",\n"
       "      \"text\" : \"a step\"\n"
       "    } ],\n"
       "    \"examples\" : [ ]\n"
       "  } ]\n"
       "}\n"))

(deftest parses-feature-with-background-scenario-outline-and-examples
  (let [feature (gherkin/parse-string sample-feature)]
    (is (= "Withdrawals" (:name feature)))
    (is (= [{:keyword "Given"
             :text "an account balance of <balance>"
             :parameters ["balance"]}]
           (:background feature)))
    (is (= "Withdraw cash" (get-in feature [:scenarios 0 :name])))
    (is (= [{:keyword "When"
             :text "the customer withdraws <amount>"
             :parameters ["amount"]}
            {:keyword "Then"
             :text "the remaining balance is <remaining>"
             :parameters ["remaining"]}]
           (get-in feature [:scenarios 0 :steps])))
    (is (= [{"balance" "100" "amount" "20" "remaining" "80"}
            {"balance" "50" "amount" "5" "remaining" "45"}]
           (get-in feature [:scenarios 0 :examples])))))

(deftest parses-feature-scenario-and-outline-tags
  (let [feature (gherkin/parse-string tagged-feature)]
    (is (= ["real_timer" "soak"] (:tags feature)))
    (is (= ["fast"] (get-in feature [:scenarios 0 :tags])))
    (is (= ["slow" "fast"] (get-in feature [:scenarios 1 :tags])))
    (testing "a scenario carries only its own tags"
      (let [untagged (gherkin/parse-string
                      "@feature_tag\nFeature: f\n  Scenario: untagged\n    Given a step\n")]
        (is (= ["feature_tag"] (:tags untagged)))
        (is (not (contains? (get-in untagged [:scenarios 0]) :tags)))))))

(deftest tags-may-sit-behind-blank-lines-and-comments
  (let [feature (gherkin/parse-string
                 "@one\n\n# a comment\nFeature: f\n@two\n\n# another\nScenario: s\n  Given a step\n")]
    (is (= ["one"] (:tags feature)))
    (is (= ["two"] (get-in feature [:scenarios 0 :tags])))))

(deftest untagged-ir-is-unchanged
  (let [feature (gherkin/parse-string plain-feature)]
    (is (= {:name "plain"
            :scenarios [{:name "plain scenario"
                         :steps [{:keyword "Given" :text "a step"}]
                         :examples []}]}
           feature))
    (is (not (contains? feature :tags)))
    (is (not (contains? (get-in feature [:scenarios 0]) :tags)))))

(deftest write-json-emits-tags-and-omits-them-when-empty
  (let [tagged (java.io.File/createTempFile "tagged" ".json")
        plain (java.io.File/createTempFile "plain" ".json")]
    (try
      (gherkin/write-json! (.getPath tagged) (gherkin/parse-string tagged-feature))
      (let [written (aps-json/read-json-file (.getPath tagged))]
        (is (= ["real_timer" "soak"] (:tags written)))
        (is (= ["fast"] (get-in written [:scenarios 0 :tags])))
        (is (= ["slow" "fast"] (get-in written [:scenarios 1 :tags]))))
      (gherkin/write-json! (.getPath plain) (gherkin/parse-string plain-feature))
      (is (= plain-json (slurp plain)))
      (is (nil? (re-find #"\"tags\"" (slurp plain))))
      (finally
        (.delete tagged)
        (.delete plain)))))

(deftest rejects-tags-in-invalid-positions
  (doseq [[source pattern]
          [["Feature: f\n@tag\nBackground:\n  Given a step\n"
            #"line 2: tag cannot precede Background:"]
           ["Feature: f\n  Scenario: s\n    @tag\n    Given a step\n"
            #"line 3: tag cannot precede a step"]
           ["Feature: f\n  Scenario Outline: s\n    Given <x>\n    @tag\n    Examples:\n      | x |\n"
            #"line 4: tag cannot precede Examples:"]
           ["Feature: f\n  Scenario Outline: s\n    Given <x>\n  Examples:\n    @tag\n    | x |\n"
            #"line 5: tag cannot precede an examples table row"]
           ["Feature: f\n@tag\n" #"line 2: tag is not followed by a feature or scenario"]
           ["@tag\n" #"line 1: tag is not followed by a feature or scenario"]
           ["Feature: f\n@tag\nfree-form narrative\n  Scenario: s\n    Given a step\n"
            #"line 2: tag is not followed by a feature or scenario"]
           ["Feature: f\n@tag\nFeature: g\n" #"line 2: tag cannot precede a second feature declaration"]
           ["Feature: f\n@\n  Scenario: s\n    Given a step\n" #"line 2: malformed tag"]
           ["Feature: f\n@tag words\n  Scenario: s\n    Given a step\n" #"line 2: malformed tag"]]]
    (is (thrown-with-msg? clojure.lang.ExceptionInfo pattern (gherkin/parse-string source))
        (str "expected an error for: " (pr-str source)))))

(deftest rejects-invalid-feature-shapes
  (testing "missing Feature declaration"
    (is (thrown-with-msg? clojure.lang.ExceptionInfo
                          #"missing feature declaration"
                          (gherkin/parse-string "Scenario: orphan\n  Given something\n"))))
  (testing "examples outside scenario"
    (is (thrown-with-msg? clojure.lang.ExceptionInfo
                          #"examples outside scenario"
                          (gherkin/parse-string "Feature: Bad\n\nExamples:\n  | x |\n  | y |\n"))))
  (testing "example row cell mismatch"
    (is (thrown-with-msg? clojure.lang.ExceptionInfo
                          #"example row has 1 cells, header has 2"
                          (gherkin/parse-string "Feature: Bad\nScenario Outline: mismatch\n  Given <x>\nExamples:\n  | x | y |\n  | 1 |\n")))))
